"""Song lyrics for the music module.

Main source is LRCLIB (lrclib.net, free, no key), which has time-synced lyrics for most
Bollywood, Punjabi and English songs. JioSaavn's own lyrics are the fallback; they are
plain text only and exist for fewer songs.
"""

from __future__ import annotations

import bisect
import html
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from utils import saavn

logger = logging.getLogger("dexel.music.lyrics")

LRCLIB_SEARCH = "https://lrclib.net/api/search"
SAAVN_LYRICS = "https://www.jiosaavn.com/api.php"
HEADERS = {"User-Agent": "Dexel Discord bot (https://dexel.tech)"}
GAP = "♪"  # shown for empty timed lines (instrumental parts)
LEAD = 0.4  # show a line slightly early to cover message edit latency

_CACHE_TTL = 3600.0
_CACHE_MAX = 200
_cache: Dict[str, Tuple[float, Optional["Lyrics"]]] = {}

_LRC_TIME = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


@dataclass
class Lyrics:
    lines: Optional[List[Tuple[float, str]]]  # (seconds, text), sorted; None when not synced
    plain: str
    source: str  # "LRCLIB" or "JioSaavn"

    @property
    def synced(self) -> bool:
        return bool(self.lines)

    def plain_lines(self) -> List[str]:
        if self.plain.strip():
            return self.plain.strip("\n").split("\n")
        return [t for _, t in (self.lines or [])]


def parse_lrc(text: str) -> List[Tuple[float, str]]:
    """'[01:02.50] words' lines -> sorted [(62.5, 'words')]. A line may carry several timestamps."""
    out: List[Tuple[float, str]] = []
    for raw in (text or "").splitlines():
        stamps = _LRC_TIME.findall(raw)
        if not stamps:
            continue
        words = _LRC_TIME.sub("", raw).strip()
        for m, sec in stamps:
            out.append((int(m) * 60 + float(sec), words))
    out.sort(key=lambda x: x[0])
    return out


def line_index(lines: List[Tuple[float, str]], pos: float) -> int:
    """Index of the line playing at `pos` seconds (-1 before the first line)."""
    return bisect.bisect_right([t for t, _ in lines], pos) - 1


def window(
    lines: List[Tuple[float, str]], pos: float, before: int = 2, after: int = 2
) -> Tuple[List[str], Optional[str], List[str]]:
    """Lines around playback position `pos` (seconds): (earlier, current, upcoming).

    `current` is None before the first line starts. Empty timed lines become GAP.
    """
    if not lines:
        return [], None, []
    times = [t for t, _ in lines]
    idx = bisect.bisect_right(times, pos) - 1
    text = [w or GAP for _, w in lines]
    if idx < 0:
        return [], None, text[:after]
    return text[max(0, idx - before):idx], text[idx], text[idx + 1: idx + 1 + after]


def clean_title(title: str) -> str:
    """'Kesariya (From "Brahmastra")' -> 'Kesariya'."""
    t = html.unescape(title or "")
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t)
    t = re.split(r"\s+-\s+|\s+\|\s+", t)[0]
    return re.sub(r"\s+", " ", t).strip() or (title or "").strip()


def split_artists(author: str) -> List[str]:
    parts = re.split(r",|&| x | feat\.? | ft\.? ", html.unescape(author or "").lower())
    return [p for p in (saavn.norm(x) for x in parts) if p]


def _pick(results: List[Dict[str, Any]], title: str, artists: List[str], duration: int) -> Optional[Dict[str, Any]]:
    """Best LRCLIB result for a song.

    Must match the title, share an artist and be within 5s of the length. Among those:
    synced first, then within 2s, then not a translated copy (translated uploads interleave
    an English line after each original line, so they have far more lines than the plain
    version), then fewest bracketed lines, then the closest length.
    """
    want = saavn.norm(title)
    ok = []
    for r in results:
        if r.get("instrumental") or not (r.get("syncedLyrics") or r.get("plainLyrics")):
            continue
        got = saavn.norm(str(r.get("trackName", "")))
        if not (got == want or got.startswith(want) or want.startswith(got)):
            continue
        r_artist = saavn.norm(str(r.get("artistName", "")))
        if artists and not any(a in r_artist for a in artists):
            continue
        diff = abs(float(r.get("duration") or 0) - duration) if duration else 0
        if duration and diff > 5:
            continue
        text = r.get("syncedLyrics") or r.get("plainLyrics") or ""
        lines = [l for l in (_LRC_TIME.sub("", x).strip() for x in text.splitlines()) if l]
        ok.append((r, diff, len(lines), sum(1 for l in lines if "(" in l or "[" in l)))
    if not ok:
        return None
    synced_counts = [n for r, _, n, _ in ok if r.get("syncedLyrics") and n]
    fewest = min(synced_counts) if synced_counts else 0

    def key(item: Tuple[Dict[str, Any], float, int, int]) -> Tuple[Any, ...]:
        r, diff, n, brackets = item
        translated = bool(fewest) and n > fewest * 1.4
        return (0 if r.get("syncedLyrics") else 1, diff > 2, translated, brackets, diff)

    return min(ok, key=key)[0]


async def _get_json(session: aiohttp.ClientSession, url: str, params: Dict[str, str], timeout: float) -> Any:
    async with session.get(url, params=params, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
        if resp.status != 200:
            return None
        return json.loads(await resp.text())


async def _from_lrclib(session: aiohttp.ClientSession, title: str, artists: List[str], duration: int) -> Optional[Lyrics]:
    queries = [{"track_name": title}]
    if artists:
        queries.append({"q": f"{title} {artists[0]}"})
    for params in queries:
        try:
            data = await _get_json(session, LRCLIB_SEARCH, params, 3.0)
        except Exception as e:
            logger.debug(f"[Lyrics] LRCLIB search failed for '{title[:40]}': {e}")
            continue
        hit = _pick(data if isinstance(data, list) else [], title, artists, duration)
        if hit:
            synced = parse_lrc(hit.get("syncedLyrics") or "")
            return Lyrics(lines=synced or None, plain=hit.get("plainLyrics") or "", source="LRCLIB")
    return None


async def _from_saavn(session: aiohttp.ClientSession, song_id: str) -> Optional[Lyrics]:
    params = {
        "__call": "lyrics.getLyrics", "ctx": "web6dot0", "api_version": "4",
        "_format": "json", "_marker": "0", "lyrics_id": song_id,
    }
    try:
        data = await _get_json(session, SAAVN_LYRICS, params, 3.0)
    except Exception as e:
        logger.debug(f"[Lyrics] JioSaavn lyrics failed for {song_id}: {e}")
        return None
    text = (data or {}).get("lyrics") if isinstance(data, dict) else None
    if not text:
        return None
    plain = html.unescape(re.sub(r"<br\s*/?>", "\n", text))
    return Lyrics(lines=None, plain=plain, source="JioSaavn")


async def fetch(
    session: aiohttp.ClientSession,
    title: str,
    author: str,
    duration: int,
    *,
    key: str,
    saavn_id: Optional[str] = None,
) -> Optional[Lyrics]:
    """Lyrics for a song, or None. Cached for an hour by `key` (the track identifier)."""
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and cached[0] > now:
        return cached[1]

    clean = clean_title(title)
    artists = split_artists(author)
    found = await _from_lrclib(session, clean, artists, duration)
    if not found and saavn_id:
        found = await _from_saavn(session, saavn_id)

    if len(_cache) >= _CACHE_MAX:
        for k in [k for k, v in _cache.items() if v[0] <= now] or list(_cache)[: _CACHE_MAX // 4]:
            _cache.pop(k, None)
    _cache[key] = (now + _CACHE_TTL, found)
    return found
