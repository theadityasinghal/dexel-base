import logging
from typing import Dict, Any, Optional, List
from utils.agent.context import ToolContext
from utils.agent.registry import registry, SUBAGENTS

logger = logging.getLogger("dexel.agent.discovery")

# Tool category descriptions for agent self-discovery
TOOL_CATEGORY_DESCRIPTIONS = {
    "admin": "Server management, channel/category/role creation, permission overwrites, webhooks, and multi-phase staging plans.",
    "moderation": "Safety enforcement, kicks, bans, unbans, timeouts, warnings, message purges, channel lockdowns, and automod.",
    "discord": "Server inspection, channel lookups, member search, role hierarchy inspection, and overview stats.",
    "external": "Live Google Web Search, webpage content reader, arXiv research paper search, LeetCode stats, math calculator, and AI image generation (FLUX, Z-Image, Dreamshaper, Klein).",
    "memory": "Long-term memory management for users across conversations.",
    "support": "Ticketing diagnostics, semantic vector FAQ search, and server rules retrieval.",
    "discovery": "Self-discovery tools to inspect Dexel's available tools, commands, categories, and parameters.",
}


@registry.register(
    name="list_bot_tools",
    description=(
        "Search or list available autonomous agent tools across all 6 specialists in Dexel. "
        "Use this to find which specialist subagent to delegate to for any task. "
        "Filter by search query keyword (e.g. 'prune', 'webhook', 'soundboard', 'ban') "
        "or by category ('admin', 'moderation', 'discord', 'external', 'memory', 'support', 'discovery')."
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keyword to match against tool names and descriptions (e.g. 'prune', 'emoji', 'audit', 'invite', 'reaction').",
            },
            "category": {
                "type": "string",
                "description": "Optional category filter: 'admin', 'moderation', 'discord', 'external', 'memory', 'support', 'discovery'.",
            },
        },
    },
    category="discovery",
    subagent="general",
)
async def list_bot_tools(
    ctx: ToolContext,
    query: Optional[str] = None,
    category: Optional[str] = None,
) -> Dict[str, Any]:
    """Returns matching agent tools with their owning specialist subagent and delegation guidance."""
    cat_filter = category.lower().strip() if category else None
    query_filter = query.lower().strip() if query else None

    # Keyword search mode
    if query_filter:
        matches = []
        for name, entry in registry._tools.items():
            tool_cat = entry.get("category", "general")
            if cat_filter and cat_filter != tool_cat and cat_filter not in tool_cat:
                continue

            tool_desc = entry.get("description", "")
            tool_subagent = entry.get("subagent", "general")

            # Check if query matches name, description, category, or subagent
            if (
                query_filter in name.lower()
                or query_filter in tool_desc.lower()
                or query_filter in tool_cat.lower()
                or query_filter in tool_subagent.lower()
            ):
                matches.append({
                    "name": name,
                    "specialist": tool_subagent,
                    "category": tool_cat,
                    "description": tool_desc,
                    "required_permission": entry.get("required_perm") or "None",
                    "delegation_instruction": (
                        f"Delegate to specialist '{tool_subagent}' using delegate_to_specialist"
                        if tool_subagent != "general"
                        else "Callable directly by orchestrator."
                    ),
                })

        return {
            "status": "success",
            "query": query,
            "category_filter": category or "all",
            "matches_found": len(matches),
            "tools": matches[:25],
        }

    # Category catalog mode
    catalog: Dict[str, List[Dict[str, str]]] = {}
    for name, entry in registry._tools.items():
        tool_cat = entry.get("category", "general")
        if cat_filter and cat_filter != tool_cat and cat_filter not in tool_cat:
            continue

        if tool_cat not in catalog:
            catalog[tool_cat] = []

        subagent_name = entry.get("subagent", "general")
        catalog[tool_cat].append({
            "name": name,
            "specialist": subagent_name,
            "description": entry.get("description", ""),
            "required_perm": entry.get("required_perm") or "None",
            "owner_only": entry.get("owner_only", False),
        })

    return {
        "status": "success",
        "filter": category or "all",
        "total_tools": sum(len(tools) for tools in catalog.values()),
        "categories_overview": TOOL_CATEGORY_DESCRIPTIONS,
        "tools_by_category": catalog,
    }


@registry.register(
    name="get_tool_info",
    description="Get detailed schema, parameter requirements, required permissions, and purpose for a specific Dexel agent tool.",
    parameters={
        "type": "object",
        "properties": {
            "tool_name": {
                "type": "string",
                "description": "Exact name of the tool to inspect (e.g. 'stage_channel_creation', 'web_search', 'search_faq').",
            }
        },
        "required": ["tool_name"],
    },
    category="discovery",
)
async def get_tool_info(ctx: ToolContext, tool_name: str) -> Dict[str, Any]:
    """Returns detailed information about a specific tool."""
    name_clean = tool_name.strip()
    entry = registry._tools.get(name_clean)
    if not entry:
        available_matches = [t for t in registry._tools if name_clean in t]
        return {
            "error": f"Tool '{tool_name}' not found.",
            "suggestion": f"Did you mean: {', '.join(available_matches[:3])}" if available_matches else "Use 'list_bot_tools' to see all tools.",
        }

    return {
        "name": name_clean,
        "description": entry.get("description", ""),
        "category": entry.get("category", "general"),
        "subagent": entry.get("subagent", "general"),
        "owner_only": entry.get("owner_only", False),
        "required_permission": entry.get("required_perm") or "None",
        "parameters_schema": entry.get("parameters", {}),
    }


@registry.register(
    name="list_bot_commands",
    description="List user-facing Discord slash commands in Dexel, grouped by feature area (ai, moderation, tickets, economy, giveaways, reminders, activity, server, games, utility, premium).",
    parameters={
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "description": "Optional category filter: 'ai', 'moderation', 'tickets', 'giveaways', 'reminders', 'activity', 'server', 'games', 'utility', 'premium'.",
            }
        },
    },
    category="discovery",
)
async def list_bot_commands(ctx: ToolContext, category: Optional[str] = None) -> Dict[str, Any]:
    """Returns a structured directory of Dexel's slash commands."""
    try:
        from cogs.meta.help import CATEGORIES, COMMANDS
    except ImportError:
        CATEGORIES, COMMANDS = {}, {}

    cat_filter = category.lower().strip() if category else None
    results = {}

    for cat_id, (title, summary) in CATEGORIES.items():
        if cat_id == "home":
            continue
        if cat_filter and cat_filter != cat_id and cat_filter not in cat_id and cat_filter not in title.lower():
            continue

        lines = [line.strip() for line in summary.split("\n") if "`" in line]
        results[cat_id] = {
            "title": title,
            "commands": lines,
        }

    return {
        "status": "success",
        "filter": category or "all",
        "command_groups": results,
        "note": "Use 'get_command_info' with any command name (e.g. '/ai setup') for in-depth parameter details.",
    }


@registry.register(
    name="get_command_info",
    description="Get comprehensive details, parameters, required permissions, and usage instructions for any user-facing Discord slash command in Dexel.",
    parameters={
        "type": "object",
        "properties": {
            "command_name": {
                "type": "string",
                "description": "Name of the command to inspect (e.g. 'ai setup', 'ban', 'ticket config', 'giveaway create', 'greeting').",
            }
        },
        "required": ["command_name"],
    },
    category="discovery",
)
async def get_command_info(ctx: ToolContext, command_name: str) -> Dict[str, Any]:
    """Returns detailed documentation for a specific Discord command."""
    clean_name = command_name.strip().lstrip("/").lower()

    try:
        from cogs.meta.help import COMMANDS
    except ImportError:
        COMMANDS = {}

    cmd_info = COMMANDS.get(clean_name)
    if not cmd_info:
        # Search by partial match
        matches = [k for k in COMMANDS if clean_name in k or k in clean_name]
        if matches:
            cmd_info = COMMANDS[matches[0]]
            clean_name = matches[0]

    if not cmd_info:
        return {
            "error": f"Command '/{command_name}' not found in command registry.",
            "suggestion": "Call 'list_bot_commands' to see all registered slash commands.",
        }

    return {
        "command": cmd_info.get("name", f"/{clean_name}"),
        "category": cmd_info.get("category", "General"),
        "description": cmd_info.get("description", ""),
        "usage": cmd_info.get("usage", ""),
        "required_permissions": cmd_info.get("permissions", "None"),
        "parameters": [
            {"name": p[0], "optional": p[1], "description": p[2]}
            for p in (cmd_info.get("parameters") or [])
        ],
        "notes": cmd_info.get("notes"),
    }
