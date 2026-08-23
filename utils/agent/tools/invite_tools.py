from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Union
import discord
from utils.agent.registry import registry
from utils.agent.context import ToolContext
from utils.invite_graph import parse_graph_duration


@registry.register(
    name="get_user_invite_stats",
    description="Check regular, leaves, fakes, net invites, and server recruiter rank for a user.",
    parameters={
        "type": "object",
        "properties": {
            "user_id": {
                "type": "string",
                "description": "The Discord User ID, mention, or username to look up. If omitted, checks calling user's invites.",
            }
        },
    },
    category="community",
    subagent="community",
)
async def get_user_invite_stats(ctx: ToolContext, user_id: Optional[Union[int, str, float]] = None) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Invite tracking statistics can only be viewed within a Discord server."}

    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    target_id = ctx.author_id
    if user_id is not None:
        clean = str(user_id).strip()
        try:
            target_id = int(float(clean))
        except Exception:
            clean_digits = "".join(filter(str.isdigit, clean))
            if clean_digits:
                target_id = int(clean_digits)

    stats = await db.get_user_invites(ctx.guild.id, target_id)
    rank, total_recruiters = await db.get_user_invite_rank(ctx.guild.id, target_id)

    target_user = ctx.guild.get_member(target_id) or ctx.bot.get_user(target_id)
    username = getattr(target_user, "display_name", str(target_id))

    return {
        "guild_id": ctx.guild.id,
        "guild_name": ctx.guild.name,
        "user_id": target_id,
        "username": username,
        "net_invites": stats["net"],
        "regular_joins": stats["regular"],
        "leaves": stats["leaves"],
        "fake_accounts": stats["fakes"],
        "server_rank": rank if rank > 0 else "Unranked",
        "total_recruiters": total_recruiters,
    }


@registry.register(
    name="get_invite_leaderboard",
    description="Fetch top recruiters in the server ordered by Net Invites.",
    parameters={
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "Number of leaderboard positions to fetch (1 to 15, default 5).",
            }
        },
    },
    category="community",
    subagent="community",
)
async def get_invite_leaderboard(ctx: ToolContext, limit: int = 5) -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Invite leaderboards are only available inside a Discord server."}

    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    clamped_limit = min(max(1, limit), 15)
    rows = await db.get_invite_leaderboard(ctx.guild.id, limit=clamped_limit)
    total_recruiters = await db.get_total_recruiters_count(ctx.guild.id)
    vanity_count = await db.get_guild_vanity_join_count(ctx.guild.id)

    entries = []
    for rank, row in enumerate(rows, start=1):
        uid = row["user_id"]
        member = ctx.guild.get_member(uid)
        name = getattr(member, "display_name", f"User {uid}")
        entries.append({
            "rank": rank,
            "user_id": uid,
            "username": name,
            "net_invites": row["net"],
            "regular": row["regular"],
            "leaves": row["leaves"],
            "fakes": row["fakes"],
        })

    caller_rank, _ = await db.get_user_invite_rank(ctx.guild.id, ctx.author_id)
    caller_stats = await db.get_user_invites(ctx.guild.id, ctx.author_id)

    return {
        "guild_id": ctx.guild.id,
        "guild_name": ctx.guild.name,
        "top_recruiters": entries,
        "vanity_joins": vanity_count,
        "total_recruiters": total_recruiters,
        "caller_rank": caller_rank if caller_rank > 0 else "Unranked",
        "caller_net_invites": caller_stats["net"],
    }


@registry.register(
    name="get_guild_invite_overview",
    description="Fetch server-wide invite growth, joins, leaves, fakes, and net change over a time window.",
    parameters={
        "type": "object",
        "properties": {
            "duration": {
                "type": "string",
                "description": "Time window to analyze, e.g., '7d', '14d', '30d', '90d', 'all' (default: '30d').",
            }
        },
    },
    category="community",
    subagent="community",
)
async def get_guild_invite_overview(ctx: ToolContext, duration: str = "30d") -> Dict[str, Any]:
    if not ctx.guild:
        return {"error": "Server invite analytics are only available within a Discord server."}

    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    since_dt, duration_label, _ = parse_graph_duration(duration)
    analytics = await db.get_guild_invite_analytics(ctx.guild.id, since_dt=since_dt)

    return {
        "guild_id": ctx.guild.id,
        "guild_name": ctx.guild.name,
        "total_members": ctx.guild.member_count,
        "duration": duration_label,
        "total_joins": analytics["total_joins"],
        "total_leaves": analytics["total_leaves"],
        "total_fakes": analytics["total_fakes"],
        "net_growth": analytics["net_growth"],
        "vanity_joins": analytics["vanity_joins"],
        "active_recruiters": analytics["active_recruiters"],
    }
