"""Saving live voice state so music and /talk pick up where they left off after a restart.

State lives in `voice_resume_state` (one row per guild and kind). Cogs mark a guild dirty when
something changes; `ResumeSaver.tick()` writes dirty guilds at most every `interval` seconds
(a forced save writes right away). A row older than `RESUME_MAX_AGE` is never restored.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Set, Tuple

logger = logging.getLogger("dexel.voice.resume")

RESUME_MAX_AGE = 10 * 60
SAVE_INTERVAL = 15.0

# guild_id -> (channel_id, payload), or None when there is nothing to save any more
Snapshot = Optional[Tuple[int, Dict[str, Any]]]


def key_fingerprint(key: Optional[str]) -> Optional[str]:
    """Stable, non-reversible tag for an API key, so saved state never holds the key itself."""
    if not key:
        return None
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def get_db(bot: Any) -> Any:
    db = getattr(bot, "db_manager", None)
    if db is not None and hasattr(db, "save_voice_state"):
        return db
    return None


class ResumeSaver:
    """Debounced writer for one kind of voice state."""

    def __init__(
        self,
        bot: Any,
        kind: str,
        build: Callable[[int], Awaitable[Snapshot]],
        interval: float = SAVE_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bot = bot
        self.kind = kind
        self.build = build
        self.interval = interval
        self.clock = clock
        self.dirty: Set[int] = set()
        self.last_saved: Dict[int, float] = {}

    def mark(self, guild_id: int) -> None:
        self.dirty.add(guild_id)

    def due(self, guild_id: int, now: float) -> bool:
        return guild_id in self.dirty and now - self.last_saved.get(guild_id, float("-inf")) >= self.interval

    async def tick(self) -> None:
        """Writes every dirty guild whose last save is at least `interval` old."""
        now = self.clock()
        for guild_id in [g for g in self.dirty if self.due(g, now)]:
            await self.save(guild_id)

    async def save(self, guild_id: int) -> None:
        """Writes one guild now (or deletes its row when there is nothing to keep)."""
        self.dirty.discard(guild_id)
        self.last_saved[guild_id] = self.clock()
        db = get_db(self.bot)
        if db is None:
            return
        try:
            snap = await self.build(guild_id)
            if snap is None:
                await db.delete_voice_state(guild_id, self.kind)
            else:
                channel_id, payload = snap
                await db.save_voice_state(guild_id, self.kind, channel_id, payload)
        except Exception:
            logger.debug("Could not save %s state for guild %s", self.kind, guild_id, exc_info=True)

    async def forget(self, guild_id: int) -> None:
        """The session really ended: nothing to resume."""
        self.dirty.discard(guild_id)
        self.last_saved.pop(guild_id, None)
        db = get_db(self.bot)
        if db is None:
            return
        try:
            await db.delete_voice_state(guild_id, self.kind)
        except Exception:
            logger.debug("Could not delete %s state for guild %s", self.kind, guild_id, exc_info=True)

    async def load(self) -> list:
        """Fresh rows to restore; stale ones are deleted."""
        db = get_db(self.bot)
        if db is None:
            return []
        try:
            rows = await db.load_voice_states(self.kind, RESUME_MAX_AGE)
            await db.delete_stale_voice_states(self.kind, RESUME_MAX_AGE)
            return rows
        except Exception:
            logger.debug("Could not load %s state", self.kind, exc_info=True)
            return []


def run_once_after_ready(bot: Any, flag: str) -> bool:
    """True the first time it's called for `flag` in this process (on_ready can fire again on reconnects)."""
    done = getattr(bot, "_voice_resume_done", None)
    if done is None:
        done = set()
        setattr(bot, "_voice_resume_done", done)
    if flag in done:
        return False
    done.add(flag)
    return True


def humans_in(channel: Any) -> bool:
    return any(not getattr(m, "bot", False) for m in getattr(channel, "members", []) or [])
