import aiohttp
import io
import re
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


def resolve_guild_sticker(guild: Optional[discord.Guild], sticker_id_or_name: Union[int, str]) -> Optional[discord.GuildSticker]:
    """Resolves a guild custom sticker by ID or name."""
    if not guild or sticker_id_or_name is None:
        return None

    s = str(sticker_id_or_name).strip()
    if s.isdigit():
        target_id = int(s)
        for st in guild.stickers:
            if st.id == target_id:
                return st

    q_lower = s.lower()
    for st in guild.stickers:
        if st.name.lower() == q_lower:
            return st

    for st in guild.stickers:
        if q_lower in st.name.lower():
            return st

    return None


@registry.register(
    name="list_guild_stickers",
    description="List all custom stickers uploaded to the server with names, tags, and IDs.",
    parameters={"type": "object", "properties": {}},
    category="admin",
    subagent="server_admin",
)
async def list_guild_stickers(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stickers are server-only."}

    stickers = ctx.guild.stickers
    sticker_list = []
    for st in stickers:
        sticker_list.append({
            "id": st.id,
            "name": st.name,
            "description": st.description or "",
            "emoji_tag": st.emoji,
            "format": st.format.name if hasattr(st, "format") else "png",
            "url": st.url,
        })

    return {
        "server": ctx.guild.name,
        "total_stickers": len(sticker_list),
        "stickers": sticker_list,
    }


@registry.register(
    name="create_guild_sticker",
    description="Upload a new custom sticker to the server using an image URL or PNG/APNG link, name, and emoji tag. Requires 'manage_guild_expressions' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The name of the new sticker (2-30 characters)."},
            "image_url": {"type": "string", "description": "Direct image URL for the sticker (PNG or APNG, max 512KB)."},
            "emoji_tag": {"type": "string", "description": "Discord standard emoji tag representing the sticker (e.g. '🎉', 'smile')."},
            "description": {"type": "string", "description": "Optional sticker description (up to 100 characters)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the sticker."},
        },
        "required": ["name", "image_url", "emoji_tag"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def create_guild_sticker(
    ctx: ToolContext,
    name: str,
    image_url: str,
    emoji_tag: str,
    description: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stickers can only be created in a server."}

    me = ctx.guild.me
    if not getattr(me.guild_permissions, "manage_guild_expressions", False) and not getattr(me.guild_permissions, "manage_emojis_and_stickers", False):
        return {"error": "Dexel lacks the 'Manage Guild Expressions' permission."}

    clean_name = name.strip()
    clean_tag = emoji_tag.strip()
    clean_desc = (description or "").strip()[:100]
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Sticker creation requested'}"

    # Download sticker image bytes
    from utils.network import UnsafeURLError, safe_get

    try:
        status, image_bytes, _, _ = await safe_get(image_url.strip(), timeout=10.0, max_bytes=524288 + 1)
    except UnsafeURLError as e:
        return {"error": f"That image address can't be fetched: {e}"}
    except Exception:
        return {"error": "Error downloading the sticker image."}
    if status != 200:
        return {"error": f"Failed to download sticker image from URL (HTTP {status})."}

    if len(image_bytes) > 524288:  # 512 KB
        return {"error": "Sticker image file size exceeds the Discord 512 KB limit."}

    async def _execute_create_sticker():
        file = discord.File(io_bytes := io.BytesIO(image_bytes), filename="sticker.png")
        sticker = await ctx.guild.create_sticker(
            name=clean_name,
            description=clean_desc,
            emoji=clean_tag,
            file=file,
            reason=mod_reason,
        )
        return f"Created Sticker **{sticker.name}** (`{sticker.id}`) with tag {sticker.emoji}."

    ctx.staged_actions.append({
        "name": "create_guild_sticker",
        "action_type": "🖼️ Create Server Sticker",
        "target_name": clean_name,
        "target_id": "New Sticker",
        "reason": reason or "Sticker creation requested",
        "description": f"Create sticker '{clean_name}' (Tag: {clean_tag})",
        "impact_details": f"Tag: {clean_tag}, Description: {clean_desc or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_sticker,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_guild_sticker",
        "sticker_name": clean_name,
        "emoji_tag": clean_tag,
        "instruction": f"Sticker '{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_guild_sticker",
    description="Delete a custom sticker from the server by name or ID. Requires 'manage_guild_expressions' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "sticker_id": {"type": "string", "description": "The name or ID of the sticker to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the sticker."},
        },
        "required": ["sticker_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def delete_guild_sticker(
    ctx: ToolContext,
    sticker_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stickers are server-only."}

    sticker = resolve_guild_sticker(ctx.guild, sticker_id)
    if not sticker:
        return {"error": f"Sticker '{sticker_id}' not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Sticker deletion requested'}"

    async def _execute_delete_sticker():
        await sticker.delete(reason=mod_reason)
        return f"Deleted sticker **{sticker.name}** (`{sticker.id}`)."

    ctx.staged_actions.append({
        "name": "delete_guild_sticker",
        "action_type": "🗑️ Delete Server Sticker",
        "target_name": sticker.name,
        "target_id": str(sticker.id),
        "reason": reason or "Sticker deletion requested",
        "description": f"Delete sticker '{sticker.name}'",
        "impact_details": f"Sticker ID: {sticker.id}, Tag: {sticker.emoji}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_sticker,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_guild_sticker",
        "sticker_name": sticker.name,
        "sticker_id": sticker.id,
        "instruction": f"Deletion of sticker '{sticker.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_custom_emoji",
    description="Delete a custom emoji from the server by name, emoji representation, or ID. Requires 'manage_guild_expressions' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "emoji_id": {"type": "string", "description": "The name, <:name:id>, or ID of the emoji to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the emoji."},
        },
        "required": ["emoji_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def delete_custom_emoji(
    ctx: ToolContext,
    emoji_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Emojis are server-only."}

    s = str(emoji_id).strip()
    clean_digits = re.sub(r"[<:a-zA-Z_>]", "", s)
    target_emoji = None
    if clean_digits.isdigit():
        target_emoji = discord.utils.get(ctx.guild.emojis, id=int(clean_digits))

    if not target_emoji:
        q_lower = s.lower().strip(":")
        target_emoji = discord.utils.get(ctx.guild.emojis, name=q_lower)

    if not target_emoji:
        return {"error": f"Custom emoji '{emoji_id}' was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Emoji deletion requested'}"

    async def _execute_delete_emoji():
        await target_emoji.delete(reason=mod_reason)
        return f"Deleted custom emoji **{target_emoji.name}** (`{target_emoji.id}`)."

    ctx.staged_actions.append({
        "name": "delete_custom_emoji",
        "action_type": "🗑️ Delete Custom Emoji",
        "target_name": f":{target_emoji.name}:",
        "target_id": str(target_emoji.id),
        "reason": reason or "Emoji deletion requested",
        "description": f"Delete custom emoji ':{target_emoji.name}:'",
        "impact_details": f"Emoji ID: {target_emoji.id}, Animated: {target_emoji.animated}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_emoji,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_custom_emoji",
        "emoji_name": target_emoji.name,
        "instruction": f"Deletion of emoji ':{target_emoji.name}:' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# SOUNDBOARD SOUNDS (Discord.py 2.5+)
# ==========================================

@registry.register(
    name="list_soundboard_sounds",
    description="List all custom and default soundboard sounds available in the server. (Discord Soundboard API).",
    parameters={"type": "object", "properties": {}},
    category="admin",
    subagent="server_admin",
)
async def list_soundboard_sounds(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Soundboard sounds are server-only."}

    try:
        sounds = getattr(ctx.guild, "soundboard_sounds", [])
        if not sounds and hasattr(ctx.guild, "fetch_soundboard_sounds"):
            sounds = await ctx.guild.fetch_soundboard_sounds()

        sound_list = []
        for snd in sounds:
            sound_list.append({
                "id": snd.id,
                "name": snd.name,
                "volume": getattr(snd, "volume", 1.0),
                "emoji": getattr(snd, "emoji", None),
                "available": getattr(snd, "available", True),
            })

        return {
            "server": ctx.guild.name,
            "total_sounds": len(sound_list),
            "sounds": sound_list,
        }
    except Exception as e:
        return {"error": f"Soundboard API not supported or failed to fetch: {str(e)}"}


@registry.register(
    name="create_soundboard_sound",
    description="Upload a new custom soundboard sound to the server (MP3/OGG/WAV audio link). Requires 'create_guild_expressions' permission. Stages creation into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The title of the soundboard sound (2-32 characters)."},
            "audio_url": {"type": "string", "description": "Direct audio URL for the sound (MP3/WAV/OGG, max 512KB, max 5 seconds)."},
            "volume": {"type": "number", "description": "Volume scalar from 0.0 to 1.0 (default 1.0)."},
            "emoji": {"type": "string", "description": "Optional emoji associated with the sound."},
            "reason": {"type": "string", "description": "Audit log reason for creating the sound."},
        },
        "required": ["name", "audio_url"],
    },
    required_perm="create_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def create_soundboard_sound(
    ctx: ToolContext,
    name: str,
    audio_url: str,
    volume: float = 1.0,
    emoji: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Soundboard sounds are server-only."}

    if not hasattr(ctx.guild, "create_soundboard_sound"):
        return {"error": "Soundboard creation is not supported on this discord.py runtime version."}

    clean_name = name.strip()
    clamped_vol = max(0.0, min(volume, 1.0))
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Soundboard creation requested'}"

    # Fetch audio bytes
    from utils.network import UnsafeURLError, safe_get

    try:
        status, audio_bytes, _, _ = await safe_get(audio_url.strip(), timeout=10.0, max_bytes=524288 + 1)
    except UnsafeURLError as e:
        return {"error": f"That audio address can't be fetched: {e}"}
    except Exception:
        return {"error": "Error downloading the audio file."}
    if status != 200:
        return {"error": f"Failed to download audio file from URL (HTTP {status})."}

    if len(audio_bytes) > 524288:  # 512 KB
        return {"error": "Audio file size exceeds the 512 KB soundboard limit."}

    async def _execute_create_sound():
        snd = await ctx.guild.create_soundboard_sound(
            name=clean_name,
            sound=audio_bytes,
            volume=clamped_vol,
            emoji=emoji,
            reason=mod_reason,
        )
        return f"Created Soundboard Sound **{snd.name}** (`{snd.id}`) [Volume: {snd.volume}]."

    ctx.staged_actions.append({
        "name": "create_soundboard_sound",
        "action_type": "🔊 Create Soundboard Sound",
        "target_name": clean_name,
        "target_id": "New Sound",
        "reason": reason or "Soundboard creation requested",
        "description": f"Create soundboard sound '{clean_name}'",
        "impact_details": f"Volume: {clamped_vol}, Emoji: {emoji or 'None'}.",
        "hierarchy_check": "Passed",
        "func": _execute_create_sound,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_soundboard_sound",
        "sound_name": clean_name,
        "volume": clamped_vol,
        "instruction": f"Soundboard sound '{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_soundboard_sound",
    description="Delete an existing custom soundboard sound by name or ID. Requires 'manage_guild_expressions' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "sound_id": {"type": "string", "description": "The name or ID of the soundboard sound to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the sound."},
        },
        "required": ["sound_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def delete_soundboard_sound(
    ctx: ToolContext,
    sound_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Soundboard sounds are server-only."}

    sounds = getattr(ctx.guild, "soundboard_sounds", [])
    if not sounds and hasattr(ctx.guild, "fetch_soundboard_sounds"):
        try:
            sounds = await ctx.guild.fetch_soundboard_sounds()
        except Exception:
            pass

    s = str(sound_id).strip()
    target_sound = None
    if s.isdigit():
        t_id = int(s)
        target_sound = next((snd for snd in sounds if snd.id == t_id), None)

    if not target_sound:
        q_lower = s.lower()
        target_sound = next((snd for snd in sounds if snd.name.lower() == q_lower), None)

    if not target_sound:
        return {"error": f"Soundboard sound '{sound_id}' not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Soundboard sound deletion requested'}"

    async def _execute_delete_sound():
        await target_sound.delete(reason=mod_reason)
        return f"Deleted soundboard sound **{target_sound.name}** (`{target_sound.id}`)."

    ctx.staged_actions.append({
        "name": "delete_soundboard_sound",
        "action_type": "🗑️ Delete Soundboard Sound",
        "target_name": target_sound.name,
        "target_id": str(target_sound.id),
        "reason": reason or "Soundboard deletion requested",
        "description": f"Delete soundboard sound '{target_sound.name}'",
        "impact_details": f"Sound ID: {target_sound.id}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_sound,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_soundboard_sound",
        "sound_name": target_sound.name,
        "sound_id": target_sound.id,
        "instruction": f"Deletion of soundboard sound '{target_sound.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


# ==========================================
# EXPRESSION EDITING TOOLS (Emoji, Sticker, Soundboard)
# ==========================================

@registry.register(
    name="edit_custom_emoji",
    description="Edit an existing custom emoji's name or restricted roles. Requires 'manage_guild_expressions' permission. Stages edit into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "emoji_id": {"type": "string", "description": "The name, <:name:id>, or ID of the emoji to edit."},
            "name": {"type": "string", "description": "Optional new name for the custom emoji (2-32 characters)."},
            "roles": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of role names/IDs allowed to use this emoji (or empty list to remove all restrictions).",
            },
            "reason": {"type": "string", "description": "Audit log reason for editing the emoji."},
        },
        "required": ["emoji_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def edit_custom_emoji(
    ctx: ToolContext,
    emoji_id: Union[int, str],
    name: Optional[str] = None,
    roles: Optional[List[str]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Emojis are server-only."}

    from utils.agent.tools.admin_tools import resolve_guild_role

    s = str(emoji_id).strip()
    clean_digits = re.sub(r"[<:a-zA-Z_>]", "", s)
    target_emoji = None
    if clean_digits.isdigit():
        target_emoji = discord.utils.get(ctx.guild.emojis, id=int(clean_digits))

    if not target_emoji:
        q_lower = s.lower().strip(":")
        target_emoji = discord.utils.get(ctx.guild.emojis, name=q_lower)

    if not target_emoji:
        return {"error": f"Custom emoji '{emoji_id}' was not found in this server."}

    edit_kwargs: Dict[str, Any] = {}
    if name is not None and name.strip():
        clean_name = re.sub(r"[^a-zA-Z0-9_]", "", name.strip())[:32]
        if clean_name:
            edit_kwargs["name"] = clean_name

    if roles is not None:
        resolved_roles = []
        for r_item in roles:
            r_obj = resolve_guild_role(ctx.guild, r_item)
            if r_obj:
                resolved_roles.append(r_obj)
        edit_kwargs["roles"] = resolved_roles

    if not edit_kwargs:
        return {"error": "No valid modifications specified for emoji (name or roles)."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Emoji edit requested'}"

    async def _execute_edit_emoji():
        await target_emoji.edit(reason=mod_reason, **edit_kwargs)
        return f"Updated custom emoji **:{target_emoji.name}:** (`{target_emoji.id}`)."

    ctx.staged_actions.append({
        "name": "edit_custom_emoji",
        "action_type": "🎨 Edit Custom Emoji",
        "target_name": f":{target_emoji.name}:",
        "target_id": str(target_emoji.id),
        "reason": reason or "Emoji edit requested",
        "description": f"Edit custom emoji ':{target_emoji.name}:'",
        "impact_details": f"Changes: {', '.join(f'{k}={v}' for k, v in edit_kwargs.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_emoji,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_custom_emoji",
        "emoji_name": target_emoji.name,
        "modifications": list(edit_kwargs.keys()),
        "instruction": f"Editing emoji ':{target_emoji.name}:' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_guild_sticker",
    description="Edit an existing custom sticker's name, description, or emoji tag. Requires 'manage_guild_expressions' permission. Stages edit into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "sticker_id": {"type": "string", "description": "The name or ID of the sticker to edit."},
            "name": {"type": "string", "description": "Optional new name for the sticker (2-30 characters)."},
            "description": {"type": "string", "description": "Optional new description for the sticker (up to 100 characters)."},
            "emoji_tag": {"type": "string", "description": "Optional replacement emoji tag for the sticker."},
            "reason": {"type": "string", "description": "Audit log reason for editing the sticker."},
        },
        "required": ["sticker_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def edit_guild_sticker(
    ctx: ToolContext,
    sticker_id: Union[int, str],
    name: Optional[str] = None,
    description: Optional[str] = None,
    emoji_tag: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Stickers are server-only."}

    sticker = resolve_guild_sticker(ctx.guild, sticker_id)
    if not sticker:
        return {"error": f"Sticker '{sticker_id}' not found in this server."}

    edit_kwargs: Dict[str, Any] = {}
    if name is not None and name.strip():
        edit_kwargs["name"] = name.strip()[:30]
    if description is not None:
        edit_kwargs["description"] = description.strip()[:100]
    if emoji_tag is not None and emoji_tag.strip():
        edit_kwargs["emoji"] = emoji_tag.strip()

    if not edit_kwargs:
        return {"error": "No valid modifications specified for sticker (name, description, or emoji_tag)."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Sticker edit requested'}"

    async def _execute_edit_sticker():
        await sticker.edit(reason=mod_reason, **edit_kwargs)
        return f"Updated sticker **{sticker.name}** (`{sticker.id}`)."

    ctx.staged_actions.append({
        "name": "edit_guild_sticker",
        "action_type": "🏷️ Edit Server Sticker",
        "target_name": sticker.name,
        "target_id": str(sticker.id),
        "reason": reason or "Sticker edit requested",
        "description": f"Edit sticker '{sticker.name}'",
        "impact_details": f"Changes: {', '.join(f'{k}={v}' for k, v in edit_kwargs.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_sticker,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_guild_sticker",
        "sticker_name": sticker.name,
        "modifications": list(edit_kwargs.keys()),
        "instruction": f"Editing sticker '{sticker.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_soundboard_sound",
    description="Edit an existing custom soundboard sound's name, volume, or emoji tag. Requires 'manage_guild_expressions' permission. Stages edit into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "sound_id": {"type": "string", "description": "The name or ID of the soundboard sound to edit."},
            "name": {"type": "string", "description": "Optional new title for the sound (2-32 characters)."},
            "volume": {"type": "number", "description": "Optional volume scalar from 0.0 to 1.0."},
            "emoji": {"type": "string", "description": "Optional emoji associated with the sound."},
            "reason": {"type": "string", "description": "Audit log reason for editing the sound."},
        },
        "required": ["sound_id"],
    },
    required_perm="manage_guild_expressions",
    category="admin",
    subagent="server_admin",
)
async def edit_soundboard_sound(
    ctx: ToolContext,
    sound_id: Union[int, str],
    name: Optional[str] = None,
    volume: Optional[float] = None,
    emoji: Optional[str] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Soundboard sounds are server-only."}

    sounds = getattr(ctx.guild, "soundboard_sounds", [])
    if not sounds and hasattr(ctx.guild, "fetch_soundboard_sounds"):
        try:
            sounds = await ctx.guild.fetch_soundboard_sounds()
        except Exception:
            pass

    s = str(sound_id).strip()
    target_sound = None
    if s.isdigit():
        t_id = int(s)
        target_sound = next((snd for snd in sounds if snd.id == t_id), None)

    if not target_sound:
        q_lower = s.lower()
        target_sound = next((snd for snd in sounds if snd.name.lower() == q_lower), None)

    if not target_sound:
        return {"error": f"Soundboard sound '{sound_id}' not found in this server."}

    edit_kwargs: Dict[str, Any] = {}
    if name is not None and name.strip():
        edit_kwargs["name"] = name.strip()[:32]
    if volume is not None:
        edit_kwargs["volume"] = max(0.0, min(float(volume), 1.0))
    if emoji is not None:
        edit_kwargs["emoji"] = emoji.strip() or None

    if not edit_kwargs:
        return {"error": "No valid modifications specified for soundboard sound (name, volume, or emoji)."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'Soundboard sound edit requested'}"

    async def _execute_edit_sound():
        await target_sound.edit(reason=mod_reason, **edit_kwargs)
        return f"Updated soundboard sound **{target_sound.name}** (`{target_sound.id}`)."

    ctx.staged_actions.append({
        "name": "edit_soundboard_sound",
        "action_type": "🔊 Edit Soundboard Sound",
        "target_name": target_sound.name,
        "target_id": str(target_sound.id),
        "reason": reason or "Soundboard sound edit requested",
        "description": f"Edit soundboard sound '{target_sound.name}'",
        "impact_details": f"Changes: {', '.join(f'{k}={v}' for k, v in edit_kwargs.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_sound,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_soundboard_sound",
        "sound_name": target_sound.name,
        "modifications": list(edit_kwargs.keys()),
        "instruction": f"Editing soundboard sound '{target_sound.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }

