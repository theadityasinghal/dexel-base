"""JioSaavn search and matching for the music module.

Search goes straight to JioSaavn's web API (fast, ~150 ms). Playback is done by the
Lavalink node (LavaSrc JioSaavn source), which loads a song link and streams the audio.

JioSaavn lists the same recording once per album it appears on (original album,
compilations, mood playlists), and has plenty of covers, lofi/slowed edits and
sound-alike uploads. `dedupe()` collapses the copies; `best_match()` refuses to guess
when every result is a variant or by a different artist.
"""

from __future__ import annotations

import difflib
import html
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, List, Optional

import aiohttp

logger = logging.getLogger("dexel.music.saavn")

API = "https://www.jiosaavn.com/api.php"
SONG_LINK = "https://www.jiosaavn.com/song/x/{token}"  # LavaSrc only needs /song/<any>/<token>

# Title words that mean "not the original recording" unless the user asked for them.
VARIANT_WORDS = {
    "remix", "lofi", "lo-fi", "slowed", "reverb", "cover", "karaoke", "instrumental",
    "unplugged", "acoustic", "live", "mashup", "reprise", "version", "sped", "8d",
    "female", "male", "flip", "edit", "rendition", "tribute", "mix", "dj", "club",
    "boosted", "nightcore", "chill", "lullaby", "teaser", "promo", "snippet",
}
COMPILATION_WORDS = ("collection", "hits", "best of", "top ", "all time", "playlist", "jukebox", "vol.")


@dataclass
class SaavnSong:
    id: str
    title: str
    artists: List[str]
    album: str
    year: str
    duration: int  # seconds
    play_count: int
    perma_url: str
    image: str = ""
    score: float = 0.0
    notes: List[str] = field(default_factory=list)

    @property
    def link(self) -> str:
        """Short song link the Lavalink node can load (always under 100 chars)."""
        return SONG_LINK.format(token=self.perma_url.rstrip("/").rsplit("/", 1)[-1])

    @property
    def is_clean(self) -> bool:
        return not any(n.startswith("variant") or n == "artist-mismatch" for n in self.notes)


def norm(s: str) -> str:
    """Lowercase, drop bracketed text and punctuation. Keeps Devanagari."""
    s = html.unescape(s or "").lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"[^a-z0-9ऀ-ॿ ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9\-]+", html.unescape(s or "").lower()))


def is_compilation(song: SaavnSong) -> bool:
    album = song.album.lower()
    return any(w in album for w in COMPILATION_WORDS)


def _parse(r: dict[str, Any]) -> Optional[SaavnSong]:
    mi = r.get("more_info") or {}
    if r.get("type") != "song" or not r.get("perma_url"):
        return None
    primary = (mi.get("artistMap") or {}).get("primary_artists") or []
    try:
        return SaavnSong(
            id=str(r.get("id", "")),
            title=html.unescape(str(r.get("title", ""))),
            artists=[html.unescape(str(a.get("name", ""))) for a in primary if a.get("name")],
            album=html.unescape(str(mi.get("album", ""))),
            year=str(r.get("year", "") or ""),
            duration=int(mi.get("duration") or 0),
            play_count=int(r.get("play_count") or 0),
            perma_url=str(r["perma_url"]),
            image=str(r.get("image") or "").replace("150x150", "500x500"),
        )
    except (TypeError, ValueError):
        return None


async def search(session: aiohttp.ClientSession, query: str, limit: int = 30, timeout: float = 3.0) -> List[SaavnSong]:
    """Raw JioSaavn song search, in JioSaavn's own ranking. Returns [] on any failure."""
    params = {
        "__call": "search.getResults", "_format": "json", "_marker": "0",
        "api_version": "4", "ctx": "web6dot0", "n": str(limit), "p": "1", "q": query,
    }
    try:
        async with session.get(API, params=params, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                logger.debug(f"[Saavn] search HTTP {resp.status} for '{query[:40]}'")
                return []
            data = json.loads(await resp.text())
    except Exception as e:  # network, timeout, bad JSON
        logger.debug(f"[Saavn] search failed for '{query[:40]}': {e}")
        return []
    out = []
    for r in data.get("results") or []:
        song = _parse(r)
        if song:
            out.append(song)
    return out


def score(song: SaavnSong, title: str, artist: str = "", duration: Optional[int] = None) -> float:
    """Scores how likely `song` is the recording the user meant. Also fills `song.notes`."""
    song.notes = []
    s = 0.0
    want_t, got_t = norm(title), norm(song.title)
    sim = difflib.SequenceMatcher(None, want_t, got_t).ratio()
    if want_t and (want_t == got_t or got_t.startswith(want_t) or want_t.startswith(got_t)):
        sim = max(sim, 0.95)
    s += 50 * sim

    if artist:
        wanted = {norm(a) for a in re.split(r",|&| x | feat\.? | ft\.? ", artist.lower()) if a.strip()}
        got = {norm(a) for a in song.artists}
        hit = sum(1 for a in wanted if a and any(a in g or g in a for g in got if g))
        s += 30 * (hit / max(len(wanted), 1))
        if hit == 0:
            song.notes.append("artist-mismatch")

    asked = _words(title) | _words(artist)
    bad = (_words(song.title) & VARIANT_WORDS) - asked
    if bad:
        s -= 25
        song.notes.append("variant:" + ",".join(sorted(bad)))

    if is_compilation(song):
        s -= 6

    if duration and song.duration:
        diff = abs(duration - song.duration)
        s += 10 if diff <= 3 else 5 if diff <= 10 else -10 if diff > 30 else 0

    s += min(song.play_count, 500_000_000) / 500_000_000 * 8  # popularity tiebreak
    song.score = round(s, 1)
    return song.score


def same_recording(a: SaavnSong, b: SaavnSong) -> bool:
    """Same title (bracket text ignored), a shared artist, and length within 3s."""
    if norm(a.title) != norm(b.title) or abs(a.duration - b.duration) > 3:
        return False
    return bool({norm(x) for x in a.artists} & {norm(x) for x in b.artists})


def dedupe(songs: List[SaavnSong]) -> List[SaavnSong]:
    """One entry per recording, in the order the first copy appeared.

    From each group keeps a non-compilation copy, then the oldest (original release),
    then the most played.
    """
    groups: List[List[SaavnSong]] = []
    for s in songs:
        for g in groups:
            if same_recording(g[0], s):
                g.append(s)
                break
        else:
            groups.append([s])
    return [min(g, key=lambda s: (is_compilation(s), s.year or "9999", -s.play_count)) for g in groups]


def interpretations(query: str) -> List[tuple[str, str]]:
    """Possible (title, artist) readings of free text.

    'a - b' is read both ways (people type 'artist - title' as often as 'title - artist',
    and YouTube titles are usually 'Artist - Title'). 'title by artist' is read one way.
    Plain text is (text, '').
    """
    q = re.sub(r"\s+", " ", query).strip()
    if " - " in q:
        a, b = (p.strip() for p in q.split(" - ", 1))
        return [(a, b), (b, a)]
    if " by " in q.lower():
        idx = q.lower().index(" by ")
        return [(q[:idx].strip(), q[idx + 4:].strip())]
    return [(q, "")]


async def best_match(
    session: aiohttp.ClientSession,
    query: str,
    *,
    duration: Optional[int] = None,
) -> tuple[Optional[SaavnSong], int]:
    """Best clean match for free text.

    Each result is scored under every reading of the query and keeps its best one.
    Returns (song or None, number of results seen). None means every result was a
    cover, variant or a different artist, so nothing should play.
    """
    readings = interpretations(query)
    results = await search(session, " ".join(p for p in readings[0] if p))
    if not results and readings[0][1]:
        results = await search(session, readings[0][0])

    for s in results:
        best_score, best_notes = -1e9, []
        for title, artist in readings:
            sc = score(s, title, artist, duration)
            if sc > best_score:
                best_score, best_notes = sc, list(s.notes)
        s.score, s.notes = best_score, best_notes

    ranked = sorted(dedupe(results), key=lambda s: s.score, reverse=True)
    best = next((s for s in ranked if s.is_clean and s.score >= 45), None)
    return best, len(results)


async def alternatives(
    session: aiohttp.ClientSession,
    title: str,
    artist: str,
    duration: int = 0,
    exclude_link: str = "",
) -> List[SaavnSong]:
    """Other JioSaavn copies of the same recording (used when one copy fails to stream).

    `duration` is in seconds; when given, only copies within 5s of it count.
    """
    results = await search(session, f"{title} {artist}".strip())
    if not results:
        return []
    for s in results:
        score(s, title, artist, duration or None)
    exclude = exclude_link.rstrip("/").rsplit("/", 1)[-1] if exclude_link else ""
    return [
        s for s in sorted(results, key=lambda s: s.score, reverse=True)
        if s.is_clean
        and s.score >= 60
        and (not duration or abs(s.duration - duration) <= 5)
        and s.perma_url.rstrip("/").rsplit("/", 1)[-1] != exclude
    ]


def _title_close(want: str, got: str) -> bool:
    """The found title really is the wanted one (not just the same artist)."""
    w, g = norm(want), norm(got)
    if not w or not g:
        return False
    if w == g or w.startswith(g) or g.startswith(w):
        return True
    return difflib.SequenceMatcher(None, w, g).ratio() >= 0.75


async def match_track(
    session: aiohttp.ClientSession,
    title: str,
    artist: str = "",
    duration: Optional[int] = None,
) -> Optional[SaavnSong]:
    """Best clean JioSaavn match for a song known by title (and maybe artist and length).

    Used for playlist imports. With an artist the title is read as is. Without one (YouTube
    uploads by labels) 'a - b' is read as artist/title both ways and as 'song - movie', so each
    side is also tried as a bare title. The found title must closely match the wanted one, and
    covers, edits and other artists are refused like in best_match.
    """
    title = re.sub(r"\s+", " ", title).strip()
    if not title:
        return None
    if artist:
        readings = [(title, artist)]
    else:
        readings = interpretations(title)
        if " - " in title:
            readings += [(t, "") for t, _ in readings]
    first_artist = re.split(r",|&| x | feat\.? | ft\.? ", artist)[0].strip() if artist else ""

    def pick(results: List[SaavnSong]) -> Optional[SaavnSong]:
        best: Optional[SaavnSong] = None
        for song in dedupe(results):
            # Best reading: a clean one first (e.g. 'Song - Movie' read as a bare title beats
            # the reading that takes the movie for an artist), then the highest score.
            top_key, top_notes, top_title, top = (False, -1e9), [], "", -1e9
            for t, a in readings:
                sc = score(song, t, a, duration)
                key = (song.is_clean, sc)
                if key > top_key:
                    top_key, top_notes, top_title, top = key, list(song.notes), t, sc
            song.score, song.notes = top, top_notes
            if song.is_clean and song.score >= 45 and _title_close(top_title, song.title):
                if best is None or song.score > best.score:
                    best = song
        return best

    queries = [f"{title} {first_artist}".strip() if artist else title, readings[0][0]]
    short = re.sub(r"(?i)\b(title (track|song)|full song|lyrics?)\b", " ", readings[0][0]).strip()
    queries.append(short)
    tried = set()
    for q in queries:
        q = re.sub(r"\s+", " ", q).strip()
        if not q or q.lower() in tried:
            continue
        tried.add(q.lower())
        found = pick(await search(session, q))
        if found:
            return found
    return None
