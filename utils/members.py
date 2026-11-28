"""Member lookups that don't trust a partial cache.

Dexel starts without chunking (ready stays fast), so until a server's member list has loaded,
``guild.get_member`` only knows members Dexel has already seen. ``MemberLoader`` loads every
server's list in the background after each ready and on join; with the members intent, join,
leave and update events keep it right after that.

Use these helpers whenever an ID comes from a picker, the database, an API body or a stored record:

- ``resolve_member(guild, user_id)``: one member, or None if they really aren't in the server.
- ``resolve_members(guild, ids)``: many at once (one gateway request per 100 misses).
- ``ensure_chunked(guild)``: before reading ``guild.members`` / ``role.members`` as a whole list.
- ``display_person(bot, guild, user_id)``: name and avatar for cards and web payloads.

Lines elsewhere that read the cache directly must carry ``# cache-ok: <reason>``
(``tests/test_member_lookups.py`` enforces it).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Iterable, List, Optional

import discord

logger = logging.getLogger(__name__)

QUERY_BATCH = 100
LOAD_GAP_S = 0.5

_locks: Dict[int, asyncio.Lock] = {}


def _lock(guild_id: int) -> asyncio.Lock:
    lock = _locks.get(guild_id)
    if lock is None:
        lock = _locks[guild_id] = asyncio.Lock()
    return lock


def is_chunked(guild: Any) -> bool:
    try:
        return bool(guild.chunked)
    except Exception:
        return False


async def ensure_chunked(guild: Any) -> None:
    """Load the whole member list once; later calls return at once."""
    if guild is None or is_chunked(guild):
        return
    async with _lock(guild.id):
        if is_chunked(guild):
            return
        try:
            await guild.chunk(cache=True)
        except Exception as e:
            logger.warning("Member list load failed for guild %s: %s", getattr(guild, "id", "?"), e)


async def resolve_member(guild: Any, user_id: Any) -> Optional[discord.Member]:
    """The member with this ID, asking Discord when the cache can't be trusted. None if not a member."""
    if guild is None or user_id is None:
        return None
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    member = guild.get_member(user_id)
    fetch = getattr(guild, "fetch_member", None)
    if member is not None or is_chunked(guild) or fetch is None:
        return member
    try:
        return await fetch(user_id)
    except (discord.NotFound, discord.Forbidden):
        return None
    except Exception as e:  # network trouble: treat as unknown rather than crash the caller
        logger.debug("fetch_member %s in %s failed: %s", user_id, getattr(guild, "id", "?"), e)
        return None


async def resolve_members(guild: Any, user_ids: Iterable[Any]) -> Dict[int, discord.Member]:
    """Every listed ID that is a member, keyed by ID. Misses go out as gateway queries of 100."""
    found: Dict[int, discord.Member] = {}
    if guild is None:
        return found
    missing: List[int] = []
    for raw in user_ids:
        try:
            uid = int(raw)
        except (TypeError, ValueError):
            continue
        if uid in found or uid in missing:
            continue
        member = guild.get_member(uid)
        if member is not None:
            found[uid] = member
        else:
            missing.append(uid)
    if not missing or is_chunked(guild):
        return found
    for start in range(0, len(missing), QUERY_BATCH):
        batch = missing[start:start + QUERY_BATCH]
        try:
            members = await guild.query_members(user_ids=batch, limit=len(batch), cache=True)
        except Exception as e:
            logger.debug("query_members in %s failed, fetching one by one: %s", getattr(guild, "id", "?"), e)
            members = [m for m in await asyncio.gather(*(resolve_member(guild, u) for u in batch)) if m]
        for m in members:
            found[m.id] = m
    return found


def person_name(bot: Any, guild: Any, user_id: Any, fallback: Optional[str] = None) -> str:
    """Display name from whatever is cached (member, then user), else ``fallback`` or "User <id>". No requests."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return fallback or "Unknown"
    who = guild.get_member(uid) if guild is not None else None  # cache-ok: display only, no decision
    if who is None and bot is not None:
        who = bot.get_user(uid)
    name = getattr(who, "display_name", None) or getattr(who, "name", None) if who is not None else None
    return name or fallback or f"User {uid}"


def display_person(bot: Any, guild: Any, user_id: Any) -> Dict[str, Any]:
    """Name and avatar from whatever is cached: member, then user, then the bare ID. No requests."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return {"id": str(user_id), "name": "Unknown", "avatar": None}
    who = guild.get_member(uid) if guild is not None else None  # cache-ok: display only, no decision
    if who is None and bot is not None:
        who = bot.get_user(uid)
    if who is None:
        return {"id": str(uid), "name": f"User {uid}", "avatar": None}
    return {"id": str(uid), "name": who.display_name, "avatar": str(who.display_avatar.url)}


class MemberLoader:
    """Loads every server's member list in the background, smallest first."""

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="member-loader")

    def load_one(self, guild: Any) -> None:
        asyncio.create_task(ensure_chunked(guild), name=f"member-load-{guild.id}")

    async def _run(self) -> None:
        began = time.monotonic()
        guilds = sorted((g for g in self.bot.guilds if not is_chunked(g)),
                        key=lambda g: getattr(g, "member_count", 0) or 0)
        for guild in guilds:
            if self.bot.is_closed():
                return
            await ensure_chunked(guild)
            await asyncio.sleep(LOAD_GAP_S)
        cached = sum(len(g.members) for g in self.bot.guilds)  # cache-ok: counting what is cached
        done = sum(1 for g in self.bot.guilds if is_chunked(g))
        rss = ""
        try:
            import psutil
            rss = f", RSS {psutil.Process().memory_info().rss / 1_048_576:.0f} MB"
        except Exception:
            pass
        logger.info("Member lists loaded: %d/%d servers, %d members cached in %.0fs%s",
                    done, len(self.bot.guilds), cached, time.monotonic() - began, rss)
