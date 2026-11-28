import logging
from typing import List, Any
from utils.db import DatabaseManager
from utils.ai_cache import ai_cache

logger = logging.getLogger("dexel.memory")

MEMORY_SYSTEM_PROMPT = """You are a memory manager. You will be given a user's existing memory document and their recent conversation messages.

Your job is to output an updated memory document that reflects any new information from the conversation.

## Categories (output in this order):
1. **Instructions**: Rules the user has explicitly asked to follow going forward — tone, format, style, "always do X", "never do Y", corrections to behavior. Only include explicit rules, not inferred preferences.
2. **Identity**: Name, age, location, education, family, relationships, languages, personal interests.
3. **Career**: Current and past roles, companies, general skill areas.
4. **Projects**: Projects the user meaningfully built or committed to. ONE entry per project. Include what it does, current status, key decisions. Use the project name or short descriptor as the first words of the entry.
5. **Preferences**: Opinions, tastes, working-style preferences that apply broadly.

## Rules:
- Merge new information into existing entries rather than duplicating.
- If new info contradicts existing info, prefer the newer version.
- Remove entries that are clearly outdated or superseded.
- Preserve the user's own words verbatim where possible, especially for instructions and preferences.
- If no new relevant information exists in the conversation, output the memory document unchanged.
- Do not infer or speculate. Only record things the user explicitly stated.
- Facts stated by the assistant are only relevant if the user confirmed them.

## Format:
Use section headers for each category. One entry per line, sorted oldest first within each category.
[YYYY-MM-DD] - Entry content here.
Use [unknown] if no date is known.

## Output:
Return only the updated memory document. No commentary, no explanation, no preamble. Do not use the word "unkwown"."""


async def _memory_opted_out(db: Any, user_id: int) -> bool:
    """True when the user turned off long-term memory in their privacy settings."""
    try:
        if hasattr(db, "get_user_privacy_settings"):
            return bool((await db.get_user_privacy_settings(user_id)).get("memory_storage_opt_out"))
    except Exception:
        pass
    return False


def _clean_memory_output(text: str) -> str:
    """Strip markdown fences and treat "no memories" replies as an empty document."""
    new_memory = text.strip()
    if new_memory.startswith("```markdown"):
        new_memory = new_memory[len("```markdown"):].strip()
    elif new_memory.startswith("```"):
        new_memory = new_memory[3:].strip()
    if new_memory.endswith("```"):
        new_memory = new_memory[:-3].strip()
    if new_memory.lower() in {"no existing memories.", "no long-term memories recorded yet.",
                              "no memories recorded yet.", "none", "empty"}:
        return ""
    return new_memory


async def update_memory(
    llm_instance: Any,
    db: Any,
    user_id: int,
    pending_messages: List[str],
    current_memory: str,
) -> str:
    """Extract new user memories using LLM and save to database."""
    if await _memory_opted_out(db, user_id):
        return current_memory
    existing = current_memory or "No existing memories."
    conversation = "\n".join(pending_messages)

    prompt = (
        f"{MEMORY_SYSTEM_PROMPT}\n\n"
        f"## Existing memories:\n{existing}\n\n"
        f"## New conversation since last update:\n{conversation}"
    )

    try:
        res, tokens = await llm_instance.askllm(prompt, include_safety_prompt=False, max_output_tokens=3000)
        result = res
        if tokens > 0 and db and hasattr(db, "add_token_usage"):
            ai_cache.record_token_consumption(db, user_id, tokens)
    except Exception as e:
        logger.warning(f"[MemoryManager] Update failed for user {user_id}: {e}")
        return current_memory

    if isinstance(result, str) and result.strip():
        new_memory = result.strip()
        if isinstance(db, DatabaseManager):
            await db.set_user_memory(user_id, new_memory)
        elif hasattr(db, "execute"):
            await db.execute(
                """
                INSERT INTO user_memory (user_id, memory) VALUES ($1, $2)
                ON CONFLICT (user_id) DO UPDATE SET memory = EXCLUDED.memory
                """,
                user_id,
                new_memory,
            )
        return new_memory

    return current_memory


async def prompt_update_memory(
    llm_instance: Any,
    db: Any,
    user_id: int,
    user_prompt: str,
    current_memory: str,
) -> str:
    """Rewrite the user's memory document following their own instruction ("forget my old job", "remember X")."""
    if await _memory_opted_out(db, user_id):
        return current_memory
    existing = current_memory.strip() if current_memory else "No existing memories."
    prompt = (
        f"{MEMORY_SYSTEM_PROMPT}\n\n"
        f"## Existing memories:\n{existing}\n\n"
        f"## User's Memory Update Request:\n{user_prompt.strip()}"
    )
    try:
        result, tokens = await llm_instance.askllm(prompt, include_safety_prompt=False, max_output_tokens=3000)
        if tokens > 0 and db and hasattr(db, "add_token_usage"):
            ai_cache.record_token_consumption(db, user_id, tokens)
    except Exception as e:
        logger.warning(f"[MemoryManager] Prompt memory update failed for user {user_id}: {e}")
        return current_memory
    if isinstance(result, str) and result.strip():
        new_memory = _clean_memory_output(result)
        if hasattr(db, "set_user_memory"):
            await db.set_user_memory(user_id, new_memory)
        return new_memory
    return current_memory
