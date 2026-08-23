from datetime import datetime, timezone
from typing import Dict, Any, Optional
from utils.agent.registry import registry
from utils.agent.context import ToolContext


@registry.register(
    name="get_user_memory",
    description="Retrieve the long-term memory document stored for the calling user, containing remembered facts, preferences, instructions, and projects.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="memory",
)
async def get_user_memory(ctx: ToolContext) -> Dict[str, Any]:
    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    memory = await db.get_user_memory(ctx.author_id)
    if not memory or not memory.strip():
        return {"status": "empty", "memory": "No long-term memories currently stored for this user."}

    return {"status": "success", "memory": memory}


@registry.register(
    name="save_user_memory_fact",
    description="Explicitly save or update a permanent fact, rule, project, career, or preference in the user's long-term memory. Use this whenever the user asks to remember something, update memory, or state a persistent fact.",
    parameters={
        "type": "object",
        "properties": {
            "category": {
                "type": "string",
                "enum": ["Instructions", "Identity", "Career", "Projects", "Preferences"],
                "description": "Category of memory to update.",
            },
            "fact": {
                "type": "string",
                "description": "The exact fact or preference to remember (e.g. 'Prefers code snippets in Python', 'Works at Acme Corp', 'Building project Dexel').",
            },
        },
        "required": ["category", "fact"],
    },
    category="memory",
)
async def save_user_memory_fact(ctx: ToolContext, category: str, fact: str) -> Dict[str, Any]:
    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    current_memory = await db.get_user_memory(ctx.author_id) or ""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    new_entry = f"[{today_str}] - {fact.strip()}"

    header = f"## {category}"
    lines = current_memory.split("\n") if current_memory else []

    if header in lines:
        # Find section and append under category
        idx = lines.index(header)
        insert_idx = idx + 1
        while insert_idx < len(lines) and not lines[insert_idx].startswith("## "):
            insert_idx += 1
        lines.insert(insert_idx, new_entry)
        updated_memory = "\n".join(lines).strip()
    else:
        # Append new section
        updated_memory = (
            f"{current_memory.strip()}\n\n{header}\n{new_entry}"
            if current_memory.strip()
            else f"{header}\n{new_entry}"
        )

    await db.set_user_memory(ctx.author_id, updated_memory)
    return {
        "status": "success",
        "message": f"Saved fact under '{category}': {fact}",
        "updated_memory": updated_memory,
    }


@registry.register(
    name="clear_user_memory",
    description="Clear all long-term memories for the calling user. Only execute when user explicitly asks to forget everything or clear their memory.",
    parameters={
        "type": "object",
        "properties": {},
    },
    category="memory",
)
async def clear_user_memory(ctx: ToolContext) -> Dict[str, Any]:
    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    await db.set_user_memory(ctx.author_id, "")
    return {"status": "success", "message": "All long-term memories for your account have been successfully cleared."}
