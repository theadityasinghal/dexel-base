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
    name="update_user_memory",
    description="Update, modify, add to, or remove facts from the user's long-term memory profile using a natural language instruction (e.g. 'Remove my work context', 'Forget the JOSAA admissions project', 'User now uses Arch Linux', 'Update semester to Semester 4'). Automatically synthesizes and reorganizes the narrative memory.",
    parameters={
        "type": "object",
        "properties": {
            "instruction": {
                "type": "string",
                "description": "Natural language instruction describing what to add, update, remove, wipe, or revise in user memory.",
            },
        },
        "required": ["instruction"],
    },
    category="memory",
)
async def update_user_memory(ctx: ToolContext, instruction: str) -> Dict[str, Any]:
    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    current_memory = await db.get_user_memory(ctx.author_id) or ""
    
    from utils.memory_manager import prompt_update_memory
    from utils.llm import LLMHelper
    import logging
    mem_logger = logging.getLogger("dexel.memory_tools")
    
    llm = getattr(ctx.bot, "llm", None) if ctx.bot else None
    if not llm:
        try:
            llm = LLMHelper()
        except Exception:
            llm = None

    if llm:
        try:
            updated_memory = await prompt_update_memory(
                llm_instance=llm,
                db=db,
                user_id=ctx.author_id,
                user_prompt=instruction.strip(),
                current_memory=current_memory,
            )
            return {
                "status": "success",
                "message": f"Successfully updated memory: {instruction.strip()}",
                "updated_memory": updated_memory,
            }
        except Exception as e:
            mem_logger.error(f"[MemoryTools] Error updating memory: {e}", exc_info=True)
            return {
                "status": "error",
                "message": f"Memory update failed: {str(e)}",
            }

    return {
        "status": "error",
        "message": "Memory update synthesis unavailable. Please try again shortly.",
    }


@registry.register(
    name="set_user_memory_document",
    description="Directly overwrite or replace the user's full long-term memory document with a formatted Markdown memory summary. Use when providing a full updated profile or removing major sections directly.",
    parameters={
        "type": "object",
        "properties": {
            "memory": {
                "type": "string",
                "description": "The complete, formatted Markdown memory summary document.",
            },
        },
        "required": ["memory"],
    },
    category="memory",
)
async def set_user_memory_document(ctx: ToolContext, memory: str) -> Dict[str, Any]:
    db = ctx.db
    if not db:
        return {"error": "Database service unavailable."}

    clean_mem = memory.strip()
    if clean_mem.startswith("```markdown"):
        clean_mem = clean_mem[len("```markdown"):].strip()
    elif clean_mem.startswith("```"):
        clean_mem = clean_mem[3:].strip()
    if clean_mem.endswith("```"):
        clean_mem = clean_mem[:-3].strip()

    await db.set_user_memory(ctx.author_id, clean_mem)
    try:
        from utils.ai_cache import ai_cache
        ai_cache.update_cached_user_memory(ctx.author_id, clean_mem)
    except Exception:
        pass

    return {
        "status": "success",
        "message": "User memory document has been successfully updated.",
        "updated_memory": clean_mem,
    }


@registry.register(
    name="save_user_memory_fact",
    description="Save or update a specific fact, preference, or detail in the user's long-term memory. Use this whenever the user asks to remember something or state a persistent fact.",
    parameters={
        "type": "object",
        "properties": {
            "fact": {
                "type": "string",
                "description": "The fact, preference, or context to record in user memory.",
            },
        },
        "required": ["fact"],
    },
    category="memory",
)
async def save_user_memory_fact(ctx: ToolContext, fact: str) -> Dict[str, Any]:
    return await update_user_memory(ctx, instruction=f"Remember that {fact.strip()}")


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
    try:
        from utils.ai_cache import ai_cache
        ai_cache.update_cached_user_memory(ctx.author_id, "")
    except Exception:
        pass

    return {"status": "success", "message": "All long-term memories for your account have been successfully cleared."}
