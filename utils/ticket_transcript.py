"""Plain-text ticket transcripts (sent as ``transcript-<number>.txt`` when a ticket closes).

Pure: takes plain values and message-like objects (anything with ``author``, ``created_at``, ``content``,
``attachments``, ``components``, ``embeds``), so it is tested with ``SimpleNamespace`` fakes.

Layout:

    Ticket 042 in Dexel HQ
    Topic: Billing
    Opened by: Aria (123) on 2026-11-17 10:02 UTC
    Closed by: Mira (456) on 2026-11-17 10:40 UTC
    Served by: Mira (456)
    Reason: Premium did not unlock after paying.
    ----------------------------------------
    [2026-11-17 10:02] Aria: hi, I paid but nothing happened
    [2026-11-17 10:02] Dexel (AI): Let me check that for you.
    [2026-11-17 10:05] Dexel: [card] Staff called
    [2026-11-17 10:07] Mira: [file: receipt.png]
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, List, Optional

RULE = "-" * 40


def _when(value: Optional[datetime]) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if isinstance(value, datetime) else "unknown"


def _stamp(value: Optional[datetime]) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if isinstance(value, datetime) else "?"


def _who(user: Any) -> str:
    if user is None:
        return "unknown"
    name = getattr(user, "display_name", None) or getattr(user, "name", None) or "unknown"
    uid = getattr(user, "id", None)
    return f"{name} ({uid})" if uid else str(name)


def card_line(components: Iterable[Any]) -> str:
    """The first line of text on a V2 card (its heading), without markdown and emojis."""
    import re

    stack = list(components or [])
    while stack:
        item = stack.pop(0)
        content = getattr(item, "content", None)
        if isinstance(content, str) and content.strip():
            line = content.strip().splitlines()[0]
            line = re.sub(r"<a?:\w+:\d+>", "", line)       # custom emojis
            line = re.sub(r"[#*_`>~|-]+\s?", "", line).strip()
            if line:
                return line[:120]
        for attr in ("children", "components", "items"):
            kids = getattr(item, attr, None)
            if kids:
                stack[0:0] = list(kids)
                break
    return ""


def message_line(msg: Any, bot_id: Optional[int] = None) -> Optional[str]:
    """One transcript line for a message, or None when there is nothing to show."""
    author = getattr(msg, "author", None)
    is_bot = bool(getattr(author, "bot", False))
    is_dexel = bot_id is not None and getattr(author, "id", None) == bot_id
    name = getattr(author, "display_name", None) or getattr(author, "name", None) or "unknown"
    if is_dexel:
        name = f"{name} (AI)" if (getattr(msg, "content", "") or "").strip() else name
    elif is_bot:
        name = f"{name} (bot)"
    parts: List[str] = []
    text = (getattr(msg, "content", "") or "").strip()
    if text:
        parts.append(text)
    components = getattr(msg, "components", None) or []
    if components and not text:
        heading = card_line(components)
        if heading:
            parts.append(f"[card] {heading}")
    for emb in getattr(msg, "embeds", None) or []:
        bits = [b for b in (getattr(emb, "title", None), getattr(emb, "description", None)) if b]
        if bits:
            parts.append("[embed] " + " | ".join(str(b) for b in bits))
    for att in getattr(msg, "attachments", None) or []:
        parts.append(f"[file: {getattr(att, 'filename', 'file')}]")
    if not parts:
        return None
    body = " ".join(parts).replace("\r", "")
    body = body.replace("\n", "\n    ")
    return f"[{_stamp(getattr(msg, 'created_at', None))}] {name}: {body}"


def build(*, server: str, label: str, topic: str = "", reason: str = "", opener: Any = None,
          opened_at: Optional[datetime] = None, closer: Any = None, closed_at: Optional[datetime] = None,
          served_by: Any = None, messages: Iterable[Any] = (), bot_id: Optional[int] = None) -> str:
    head = [f"Ticket {label} in {server}"]
    if topic:
        head.append(f"Topic: {topic}")
    head.append(f"Opened by: {_who(opener)} on {_when(opened_at)}")
    head.append(f"Closed by: {_who(closer)} on {_when(closed_at)}")
    if served_by is not None:
        head.append(f"Served by: {_who(served_by)}")
    if reason:
        head.append("Reason: " + " ".join(str(reason).split()))
    lines = [line for line in (message_line(m, bot_id) for m in messages) if line]
    body = lines or ["(no messages)"]
    return "\n".join(head + [RULE] + body) + "\n"
