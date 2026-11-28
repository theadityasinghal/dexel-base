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
    description="List Dexel's slash commands, grouped by module (moderation, tickets, giveaways, music, ai, utility ...).",
    parameters={
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "description": "Optional module filter, e.g. 'moderation', 'tickets', 'giveaways', 'music', 'ai', 'utility'.",
            }
        },
    },
    category="discovery",
)
async def list_bot_commands(ctx: ToolContext, category: Optional[str] = None) -> Dict[str, Any]:
    """Every slash command from the live command tree, grouped by module."""
    from cogs.meta.help import commands_by_module, module_name

    if not ctx.bot:
        return {"error": "The command list isn't available here."}
    cat_filter = category.lower().strip() if category else None
    results = {}
    for key, cmds in commands_by_module(ctx.bot).items():
        title = module_name(key)
        if cat_filter and cat_filter not in key and cat_filter not in title.lower():
            continue
        results[key] = {"title": title, "commands": [f"/{c.qualified_name}: {c.description}" for c in cmds]}
    return {
        "status": "success",
        "filter": category or "all",
        "command_groups": results,
        "note": "Use 'get_command_info' with a command name (e.g. 'ticket setup') for its options and permissions.",
    }


@registry.register(
    name="get_command_info",
    description="Get the description, options and who may use any of Dexel's slash commands.",
    parameters={
        "type": "object",
        "properties": {
            "command_name": {
                "type": "string",
                "description": "Name of the command to inspect (e.g. 'ai config', 'ban', 'ticket setup', 'giveaway create').",
            }
        },
        "required": ["command_name"],
    },
    category="discovery",
)
async def get_command_info(ctx: ToolContext, command_name: str) -> Dict[str, Any]:
    """Details of one slash command from the live command tree."""
    from cogs.meta.help import leaf_commands, module_name, module_of, permission_text

    if not ctx.bot:
        return {"error": "The command list isn't available here."}
    clean_name = command_name.strip().lstrip("/").lower()
    cmds = leaf_commands(ctx.bot)
    cmd = next((c for c in cmds if c.qualified_name.lower() == clean_name), None)
    if cmd is None:
        cmd = next((c for c in cmds if clean_name in c.qualified_name.lower()), None)
    if cmd is None:
        return {
            "error": f"Command '/{command_name}' doesn't exist.",
            "suggestion": "Call 'list_bot_commands' to see every slash command.",
        }
    return {
        "command": f"/{cmd.qualified_name}",
        "module": module_name(module_of(cmd.qualified_name.split()[0])),
        "description": cmd.description,
        "who_can_use_it": permission_text(cmd),
        "parameters": [
            {"name": p.name, "required": p.required, "description": p.description} for p in cmd.parameters
        ],
    }
