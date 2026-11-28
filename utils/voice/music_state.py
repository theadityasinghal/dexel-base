"""Music player state for restart resume: pure build/parse helpers (no Discord or Lavalink calls)."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

MAX_QUEUE_SAVED = 200
LOOP_MODES = {"off", "queue", "song"}


def track_payload(track: Any) -> Optional[Dict[str, Any]]:
    """A track as Lavalink's own JSON (rebuildable with `wavelink.Playable(data)`), plus our extras."""
    raw = getattr(track, "raw_data", None)
    if not isinstance(raw, dict) or not raw.get("encoded"):
        return None
    extras = getattr(track, "extras", None)
    try:
        extras_dict = dict(extras) if extras is not None else {}
    except (TypeError, ValueError):
        extras_dict = {}
    return {"raw": raw, "extras": extras_dict}


def build_music_payload(player: Any, booth: Optional[Any] = None, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Snapshot of a playing player, or None when there is nothing worth resuming."""
    current = track_payload(getattr(player, "current", None))
    if current is None:
        return None
    now = time.monotonic() if now is None else now
    queue: List[Dict[str, Any]] = []
    for track in list(getattr(player, "queue", []) or [])[:MAX_QUEUE_SAVED]:
        item = track_payload(track)
        if item:
            queue.append(item)
    booth_ref = None
    if booth is not None and getattr(booth, "id", None):
        channel_id = getattr(getattr(booth, "channel", None), "id", None) or getattr(booth, "channel_id", None)
        if channel_id:
            booth_ref = {"channel_id": int(channel_id), "message_id": int(booth.id)}
    return {
        "current": current,
        "position_ms": int(getattr(player, "position", 0) or 0),
        "queue": queue,
        "loop_mode": getattr(player, "loop_mode", "off"),
        "volume": int(getattr(player, "volume", 100) or 100),
        "paused": bool(getattr(player, "paused", False)),
        "filter_key": getattr(player, "active_filter_key", "reset") or "reset",
        "autoplay_left": max(0, int(getattr(player, "autoplay_until", 0.0) - now)),
        "lyrics_on": bool(getattr(player, "lyrics_on", False)),
        "booth": booth_ref,
    }


def parse_music_payload(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Validated copy of a saved payload (bad fields fall back to defaults), or None if unusable."""
    current = payload.get("current")
    if not isinstance(current, dict) or not isinstance(current.get("raw"), dict):
        return None
    queue = [q for q in payload.get("queue") or [] if isinstance(q, dict) and isinstance(q.get("raw"), dict)]
    loop_mode = payload.get("loop_mode")
    booth = payload.get("booth") if isinstance(payload.get("booth"), dict) else None
    try:
        volume = max(0, min(1000, int(payload.get("volume", 100))))
    except (TypeError, ValueError):
        volume = 100
    try:
        position = max(0, int(payload.get("position_ms", 0)))
    except (TypeError, ValueError):
        position = 0
    return {
        "current": current,
        "position_ms": position,
        "queue": queue[:MAX_QUEUE_SAVED],
        "loop_mode": loop_mode if loop_mode in LOOP_MODES else "off",
        "volume": volume,
        "paused": bool(payload.get("paused", False)),
        "filter_key": str(payload.get("filter_key") or "reset"),
        "autoplay_left": max(0, int(payload.get("autoplay_left") or 0)),
        "lyrics_on": bool(payload.get("lyrics_on", False)),
        "booth": booth,
    }
