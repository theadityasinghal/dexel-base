import datetime
import re
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.agent.tools.moderation_tools import BatchActionPlanView


def resolve_automod_rule(rules: List[discord.AutoModRule], rule_id_or_name: Union[int, str]) -> Optional[discord.AutoModRule]:
    """Finds an AutoMod rule by integer ID, string ID, or case-insensitive name match."""
    s = str(rule_id_or_name).strip()
    if s.isdigit():
        target_id = int(s)
        for r in rules:
            if r.id == target_id:
                return r

    q_lower = s.lower()
    for r in rules:
        if r.name.lower() == q_lower:
            return r

    for r in rules:
        if q_lower in r.name.lower():
            return r

    return None


def build_automod_trigger(
    trigger_type: str,
    keywords: Optional[List[str]] = None,
    regex_patterns: Optional[List[str]] = None,
    mention_limit: Optional[int] = None,
    presets: Optional[List[str]] = None,
) -> discord.AutoModTrigger:
    """Builds a discord.AutoModTrigger based on input type and parameters."""
    t_type = trigger_type.lower().strip()
    if t_type in ("keyword", "keywords", "words"):
        return discord.AutoModTrigger(
            type=discord.AutoModRuleTriggerType.keyword,
            keyword_filter=keywords or [],
            regex_patterns=regex_patterns or [],
        )
    elif t_type in ("spam", "anti_spam"):
        return discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.spam)
    elif t_type in ("mention_spam", "mentions", "mention"):
        limit = mention_limit if mention_limit is not None else 5
        return discord.AutoModTrigger(
            type=discord.AutoModRuleTriggerType.mention_spam,
            mention_total_limit=limit,
        )
    elif t_type in ("preset", "keyword_preset", "presets"):
        preset_enums = []
        preset_map = {
            "profanity": discord.AutoModPresetType.profanity,
            "sexual_content": discord.AutoModPresetType.sexual_content,
            "slurs": discord.AutoModPresetType.slurs,
        }
        for p in (presets or ["profanity", "slurs"]):
            p_clean = p.lower().strip()
            if p_clean in preset_map:
                preset_enums.append(preset_map[p_clean])
        return discord.AutoModTrigger(
            type=discord.AutoModRuleTriggerType.keyword_preset,
            presets=preset_enums or [discord.AutoModPresetType.profanity],
        )
    else:
        return discord.AutoModTrigger(
            type=discord.AutoModRuleTriggerType.keyword,
            keyword_filter=keywords or [],
            regex_patterns=regex_patterns or [],
        )


def build_automod_actions(
    block_message: bool = True,
    custom_message: Optional[str] = None,
    alert_channel_id: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
) -> List[discord.AutoModRuleAction]:
    """Builds a list of discord.AutoModRuleAction objects."""
    actions = []
    if block_message:
        actions.append(
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.block_message,
                custom_message=custom_message,
            )
        )
    if alert_channel_id:
        alert_channel = discord.Object(id=alert_channel_id)
        actions.append(
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.send_alert_message,
                channel_id=alert_channel_id,
            )
        )
    if timeout_seconds and timeout_seconds > 0:
        clamped_sec = min(timeout_seconds, 2419200)  # max 28 days
        actions.append(
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.timeout,
                duration=datetime.timedelta(seconds=clamped_sec),
            )
        )
    if not actions:
        actions.append(discord.AutoModRuleAction(type=discord.AutoModRuleActionType.block_message))
    return actions


@registry.register(
    name="list_automod_rules",
    description="Fetch and list all active Discord AutoMod rules configured in this server. Requires 'manage_guild' permission.",
    parameters={"type": "object", "properties": {}},
    required_perm="manage_guild",
    category="moderation",
    subagent="moderation",
)
async def list_automod_rules(ctx: ToolContext) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "AutoMod rules can only be fetched in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission to inspect AutoMod rules."}

    try:
        rules = await ctx.guild.fetch_automod_rules()
        rule_list = []
        for r in rules:
            actions_desc = []
            for a in r.actions:
                if a.type == discord.AutoModRuleActionType.block_message:
                    actions_desc.append("Block Message")
                elif a.type == discord.AutoModRuleActionType.send_alert_message:
                    actions_desc.append(f"Alert Channel (<#{a.channel_id}>)")
                elif a.type == discord.AutoModRuleActionType.timeout:
                    actions_desc.append(f"Timeout ({a.duration})")
                else:
                    actions_desc.append(str(a.type.name))

            rule_list.append({
                "id": r.id,
                "name": r.name,
                "enabled": r.enabled,
                "trigger_type": r.trigger.type.name,
                "actions": actions_desc,
                "exempt_roles_count": len(r.exempt_roles),
                "exempt_channels_count": len(r.exempt_channels),
            })

        return {
            "server": ctx.guild.name,
            "total_rules": len(rule_list),
            "automod_rules": rule_list,
        }
    except Exception as e:
        return {"error": f"Failed to fetch AutoMod rules: {str(e)}"}


@registry.register(
    name="create_automod_rule",
    description="Create a native Discord AutoMod rule with keyword filter, regex, anti-spam, or mention spam triggers and actions (block, alert channel, timeout). Requires 'manage_guild' permission. Stages rule into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The title/name of the AutoMod rule."},
            "trigger_type": {
                "type": "string",
                "enum": ["keyword", "spam", "mention_spam", "preset"],
                "description": "Trigger type: 'keyword' (blocked words/regex), 'spam' (anti-spam), 'mention_spam' (excessive mentions), or 'preset' (default filter presets).",
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of words or phrases to filter (supports wildcards, e.g. ['*free nitro*', 'scam-link.com']).",
            },
            "regex_patterns": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of regex patterns to match (e.g. ['discord\\.gg\\/[a-zA-Z0-9]+']).",
            },
            "mention_limit": {
                "type": "integer",
                "description": "Max unique mentions allowed before trigger fires (for 'mention_spam', e.g. 5).",
            },
            "block_message": {"type": "boolean", "description": "Whether to block the triggering message (default true)."},
            "custom_block_message": {"type": "string", "description": "Custom message shown to the user when their message is blocked."},
            "alert_channel_id": {"type": "integer", "description": "Channel ID where moderation alerts should be posted."},
            "timeout_seconds": {"type": "integer", "description": "Duration in seconds to timeout the offending user (e.g. 300 for 5m)."},
            "enabled": {"type": "boolean", "description": "Whether the rule is enabled immediately (default true)."},
            "reason": {"type": "string", "description": "Audit log reason for creating the AutoMod rule."},
        },
        "required": ["name", "trigger_type"],
    },
    required_perm="manage_guild",
    category="moderation",
    subagent="moderation",
)
async def create_automod_rule(
    ctx: ToolContext,
    name: str,
    trigger_type: str,
    keywords: Optional[List[str]] = None,
    regex_patterns: Optional[List[str]] = None,
    mention_limit: Optional[int] = None,
    block_message: bool = True,
    custom_block_message: Optional[str] = None,
    alert_channel_id: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    enabled: bool = True,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "AutoMod rules can only be created in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission to create AutoMod rules."}

    clean_name = name.strip()
    trigger = build_automod_trigger(
        trigger_type=trigger_type,
        keywords=keywords,
        regex_patterns=regex_patterns,
        mention_limit=mention_limit,
    )
    actions = build_automod_actions(
        block_message=block_message,
        custom_message=custom_block_message,
        alert_channel_id=alert_channel_id,
        timeout_seconds=timeout_seconds,
    )
    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'AutoMod rule creation requested'}"

    async def _execute_create_automod():
        rule = await ctx.guild.create_automod_rule(
            name=clean_name,
            event_type=discord.AutoModRuleEventType.message_send,
            trigger=trigger,
            actions=actions,
            enabled=enabled,
            reason=mod_reason,
        )
        return f"Created AutoMod Rule **{rule.name}** (`{rule.id}`) [Type: {trigger_type}, Enabled: {enabled}]."

    ctx.staged_actions.append({
        "name": "create_automod_rule",
        "action_type": "🛡️ Create AutoMod Rule",
        "target_name": clean_name,
        "target_id": "New AutoMod Rule",
        "reason": reason or "AutoMod rule creation requested",
        "description": f"Create AutoMod rule '{clean_name}' ({trigger_type})",
        "impact_details": f"Type: {trigger_type}, Block: {block_message}, Alert: {alert_channel_id or 'None'}, Timeout: {timeout_seconds or 0}s.",
        "hierarchy_check": "Passed",
        "func": _execute_create_automod,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "create_automod_rule",
        "rule_name": clean_name,
        "trigger_type": trigger_type,
        "enabled": enabled,
        "instruction": f"AutoMod rule '{clean_name}' creation is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="edit_automod_rule",
    description="Edit an existing native Discord AutoMod rule (name, enabled status, keywords, or timeout actions). Requires 'manage_guild' permission. Stages changes into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "rule_id": {"type": "string", "description": "The name or ID of the AutoMod rule to edit."},
            "name": {"type": "string", "description": "New title for the rule."},
            "enabled": {"type": "boolean", "description": "Whether to enable or disable the rule."},
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Updated list of filtered keywords.",
            },
            "reason": {"type": "string", "description": "Audit log reason for modifying the rule."},
        },
        "required": ["rule_id"],
    },
    required_perm="manage_guild",
    category="moderation",
    subagent="moderation",
)
async def edit_automod_rule(
    ctx: ToolContext,
    rule_id: Union[int, str],
    name: Optional[str] = None,
    enabled: Optional[bool] = None,
    keywords: Optional[List[str]] = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "AutoMod rules can only be edited in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission to edit AutoMod rules."}

    rules = await ctx.guild.fetch_automod_rules()
    rule = resolve_automod_rule(rules, rule_id)
    if not rule:
        return {"error": f"AutoMod rule '{rule_id}' was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'AutoMod edit requested'}"
    changes: Dict[str, Any] = {}
    if name is not None:
        changes["name"] = name.strip()
    if enabled is not None:
        changes["enabled"] = enabled
    if keywords is not None:
        changes["trigger"] = discord.AutoModTrigger(
            type=rule.trigger.type,
            keyword_filter=keywords,
            regex_patterns=getattr(rule.trigger, "regex_patterns", []),
        )

    if not changes:
        return {"error": "No modifications specified for the AutoMod rule."}

    async def _execute_edit_automod():
        await rule.edit(reason=mod_reason, **changes)
        return f"Edited AutoMod Rule **{rule.name}** (`{rule.id}`)."

    ctx.staged_actions.append({
        "name": "edit_automod_rule",
        "action_type": "🛡️ Edit AutoMod Rule",
        "target_name": rule.name,
        "target_id": str(rule.id),
        "reason": reason or "AutoMod edit requested",
        "description": f"Edit AutoMod rule '{rule.name}'",
        "impact_details": f"Modifications: {', '.join(f'{k}={v}' for k, v in changes.items())}.",
        "hierarchy_check": "Passed",
        "func": _execute_edit_automod,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "edit_automod_rule",
        "rule_name": rule.name,
        "changes": list(changes.keys()),
        "instruction": f"Edits to AutoMod rule '{rule.name}' are staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }


@registry.register(
    name="delete_automod_rule",
    description="Delete an existing Discord AutoMod rule by name or ID. Requires 'manage_guild' permission. Stages deletion into Action Plan.",
    parameters={
        "type": "object",
        "properties": {
            "rule_id": {"type": "string", "description": "The name or ID of the AutoMod rule to delete."},
            "reason": {"type": "string", "description": "Audit log reason for deleting the rule."},
        },
        "required": ["rule_id"],
    },
    required_perm="manage_guild",
    category="moderation",
    subagent="moderation",
)
async def delete_automod_rule(
    ctx: ToolContext,
    rule_id: Union[int, str],
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "AutoMod rules can only be deleted in a server."}

    if not ctx.guild.me.guild_permissions.manage_guild:
        return {"error": "Dexel lacks the 'Manage Server' permission to delete AutoMod rules."}

    rules = await ctx.guild.fetch_automod_rules()
    rule = resolve_automod_rule(rules, rule_id)
    if not rule:
        return {"error": f"AutoMod rule '{rule_id}' was not found in this server."}

    mod_reason = f"Dexel AI by {ctx.author.display_name}: {reason or 'AutoMod deletion requested'}"

    async def _execute_delete_automod():
        await rule.delete(reason=mod_reason)
        return f"Deleted AutoMod Rule **{rule.name}** (`{rule.id}`)."

    ctx.staged_actions.append({
        "name": "delete_automod_rule",
        "action_type": "🗑️ Delete AutoMod Rule",
        "target_name": rule.name,
        "target_id": str(rule.id),
        "reason": reason or "AutoMod deletion requested",
        "description": f"Delete AutoMod rule '{rule.name}'",
        "impact_details": f"Rule ID: {rule.id}, Trigger: {rule.trigger.type.name}.",
        "hierarchy_check": "Passed",
        "func": _execute_delete_automod,
    })

    if not ctx.attached_view or not isinstance(ctx.attached_view, BatchActionPlanView):
        ctx.attached_view = BatchActionPlanView(ctx)
    else:
        ctx.attached_view._update_button_label()

    return {
        "status": "staged_pending_user_confirmation",
        "action": "delete_automod_rule",
        "rule_name": rule.name,
        "rule_id": rule.id,
        "instruction": f"Deletion of AutoMod rule '{rule.name}' is staged in the Action Plan. You may stage additional actions concurrently, or summarize staged actions when ready.",
    }
