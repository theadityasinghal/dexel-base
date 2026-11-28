"""Member-facing cards for AI failures, plus the per-channel back-off that keeps an outage from spamming.

Raw provider text never reaches members (it goes to the owner's error log channel through `ErrorLogger`).
`notify` posts one short card; while the same trouble continues in a channel, later failures are quiet
(30s, 1m, 2m, 4m, 8m, then 15m between cards) and only get a small reaction on the member's message.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any, Dict, List, Optional

import discord
from discord.ext import commands

from utils.ai_errors import AIErrorKind, classify
from utils.icons import text_icon

logger = logging.getLogger(__name__)

# Playful for trouble that passes by itself, plain for blocked or setup problems. No em dashes, no raw details.
ERROR_LINES: Dict[AIErrorKind, List[str]] = {
    AIErrorKind.BUSY: [
        "I'm swamped right now. Give me a moment and ask again.",
        "My brain is full of queue. Try me again in a minute.",
        "Too many people are talking to me at once. Please try again shortly.",
        "I'm a little overheated 🔥 Let me cool off, then ask again.",
        "Whoa, busy night. Try again in a bit.",
    ],
    AIErrorKind.TIMEOUT: [
        "That one took me too long to think through. Try again?",
        "I got lost in thought and ran out of time. Ask me once more.",
        "My answer got stuck on the way here. Please try again.",
        "I blinked and the answer was gone ⏳ Try again?",
    ],
    AIErrorKind.QUOTA: [
        "I've talked myself hoarse for today. Try again a little later.",
        "I'm out of thinking power for now. Check back later.",
        "My brain needs a recharge 🔋 Try again later.",
    ],
    AIErrorKind.BLOCKED: [
        "I can't answer that one. Try rephrasing it.",
        "That one got filtered before it reached me. Try asking another way.",
        "I couldn't put an answer together for that. Try different words?",
    ],
    AIErrorKind.AUTH: [
        "My AI connection needs attention. The team has been told.",
        "I can't reach my brain right now. The team has been told.",
    ],
    AIErrorKind.BAD_REQUEST: [
        "I couldn't process that request. Try again, or ask it differently.",
        "Something about that request tripped me up. Try rephrasing it.",
    ],
    AIErrorKind.UNKNOWN: [
        "Something went wrong on my end. Try again in a moment.",
        "I tripped over my own feet. Please try again.",
        "That didn't work out. Give it another go in a moment.",
        "Oops, my wires crossed 🔌 Try again shortly.",
    ],
}

# Seconds between cards in one channel while failures keep coming; the last value repeats.
BACKOFF_SCHEDULE = (30.0, 60.0, 120.0, 240.0, 480.0, 900.0)
QUIET_RESET_S = 1800.0  # no failure for this long: the next one is treated as new
MAX_KEYS = 2000

_LAST_PICK: Dict[Any, int] = {}


def pick_line(kind: AIErrorKind, key: Any = None) -> str:
    """A random line for `kind`, never the same one twice in a row for `key`."""
    lines = ERROR_LINES.get(kind) or ERROR_LINES[AIErrorKind.UNKNOWN]
    idx = random.randrange(len(lines))
    if key is not None and len(lines) > 1:
        slot = (key, kind)
        while idx == _LAST_PICK.get(slot, -1):
            idx = random.randrange(len(lines))
        if len(_LAST_PICK) > MAX_KEYS:
            _LAST_PICK.clear()
        _LAST_PICK[slot] = idx
    return lines[idx]


def build_error_view(kind: AIErrorKind, key: Any = None, line: Optional[str] = None) -> discord.ui.LayoutView:
    """One short card: alert icon and a random line."""
    text = line or pick_line(kind, key)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"{text_icon('alert')} {text}"[:1900]),
        accent_color=discord.Color.red(),
    ))
    return view


class _State:
    __slots__ = ("next_allowed", "level", "kind", "last_seen")

    def __init__(self, now: float, kind: AIErrorKind) -> None:
        self.next_allowed = now
        self.level = -1
        self.kind = kind
        self.last_seen = now


class AIErrorThrottle:
    """Exponential per-key suppression. `allow` says whether a card may be posted for this failure."""

    def __init__(self, schedule: tuple = BACKOFF_SCHEDULE, quiet_reset: float = QUIET_RESET_S) -> None:
        self.schedule = schedule
        self.quiet_reset = quiet_reset
        self._states: Dict[Any, _State] = {}

    def allow(self, key: Any, kind: AIErrorKind, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        st = self._states.get(key)
        fresh = st is None or (now - st.last_seen) > self.quiet_reset
        if fresh or st.kind != kind:
            if len(self._states) > MAX_KEYS:
                self._prune(now)
            st = self._states[key] = _State(now, kind)
            st.level = 0
            st.next_allowed = now + self.schedule[0]
            return True
        st.last_seen = now
        if now >= st.next_allowed:
            st.level = min(st.level + 1, len(self.schedule) - 1)
            st.next_allowed = now + self.schedule[st.level]
            return True
        return False

    def success(self, key: Any) -> None:
        """A reply went out fine: the next failure starts over with a card."""
        self._states.pop(key, None)

    def _prune(self, now: float) -> None:
        for k in [k for k, s in self._states.items() if now - s.last_seen > self.quiet_reset]:
            self._states.pop(k, None)


throttle = AIErrorThrottle()


async def notify(
    channel: Any,
    error: BaseException,
    *,
    reply_to: Optional[discord.Message] = None,
    key: Any = None,
    kind: Optional[AIErrorKind] = None,
    delete_after: Optional[float] = None,
) -> bool:
    """Show the friendly card for `error` unless this channel is already in back-off. True when a card was sent.

    A suppressed failure reacts on `reply_to` (when given) so the member still sees something happened.
    Never raises.
    """
    kind = kind or classify(error)
    key = key if key is not None else getattr(channel, "id", None)
    if throttle.allow(key, kind):
        view = build_error_view(kind, key)
        reference = None
        if reply_to is not None:
            try:
                reference = reply_to.to_reference(fail_if_not_exists=False)
            except Exception:
                reference = None
        for ref in (reference, None):
            try:
                await channel.send(view=view, reference=ref, delete_after=delete_after, silent=True)
                return True
            except discord.Forbidden:
                return False
            except discord.HTTPException:
                if ref is None:
                    return False
            except Exception:
                return False
        return False
    if reply_to is not None:
        try:
            await reply_to.add_reaction("⚠️")
        except Exception:
            pass
    return False


def note_success(key: Any) -> None:
    throttle.success(key)


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
