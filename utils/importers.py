"""Read song lists from Spotify and YouTube playlists/albums so they can be matched on JioSaavn.

Dexel plays everything from JioSaavn, so an import only needs each song's title, artist and
length. No platform login is used:

- Spotify: the public embed page (open.spotify.com/embed/...) carries the track list in its
  __NEXT_DATA__ JSON. It lists the first 100 songs of a playlist (albums are always complete).
- YouTube / YouTube Music: the YouTube Data API v3 with a plain API key (config.YOUTUBE_API_KEY).
  YouTube Music albums are playlists too (ids starting OLAK5uy_).

JioSaavn playlist and album links don't need this module: the Lavalink node loads them directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiohttp

from utils import saavn

logger = logging.getLogger("dexel.music.import")

BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
YT_API = "https://www.googleapis.com/youtube/v3"
SPOTIFY_EMBED_CAP = 100
MATCH_CONCURRENCY = 5

_SPOTIFY = re.compile(r"open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?(?:embed/)?(playlist|album)/([A-Za-z0-9]{10,40})", re.I)
_SPOTIFY_URI = re.compile(r"^spotify:(playlist|album):([A-Za-z0-9]{10,40})$", re.I)
_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
_SAAVN = re.compile(r"jiosaavn\.com/(?:s/)?(album|playlist|featured)/", re.I)
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


class ImportFailed(Exception):
    """A link that can't be imported. The message is shown to the user."""


@dataclass
class Link:
    platform: str  # "spotify" | "youtube" | "jiosaavn"
    kind: str  # "playlist" | "album"
    id: str
    url: str

    @property
    def platform_name(self) -> str:
        return {"spotify": "Spotify", "youtube": "YouTube", "jiosaavn": "JioSaavn"}[self.platform]


@dataclass
class SourceSong:
    title: str
    artist: str = ""
    duration: Optional[int] = None  # seconds, None when unreliable
    skip: bool = False  # not a single song (a jukebox or compilation video); counted as not found

    @property
    def label(self) -> str:
        return f"{self.title} · {self.artist}" if self.artist else self.title


@dataclass
class Source:
    name: str
    songs: List[SourceSong] = field(default_factory=list)
    note: str = ""  # e.g. "Spotify shows only the first 100 songs."


def parse_link(text: str) -> Optional[Link]:
    """Spotify, YouTube or JioSaavn playlist/album link, or None if it isn't one."""
    text = (text or "").strip()
    m = _SPOTIFY_URI.match(text)
    if m:
        return Link("spotify", m.group(1).lower(), m.group(2), text)
    if not text.startswith(("http://", "https://")):
        return None
    m = _SPOTIFY.search(text)
    if m:
        return Link("spotify", m.group(1).lower(), m.group(2), text)
    if _SAAVN.search(text):
        kind = "album" if "/album/" in text.lower() else "playlist"
        return Link("jiosaavn", kind, text, text)
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return None
    if (parsed.hostname or "").lower() in _YT_HOSTS:
        list_id = (urllib.parse.parse_qs(parsed.query).get("list") or [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{2,64}", list_id):
            kind = "album" if list_id.startswith("OLAK5uy_") else "playlist"
            return Link("youtube", kind, list_id, text)
    return None


# --------------------------------------------------------------------------------------------
# Title cleaning
# --------------------------------------------------------------------------------------------

_YT_NOISE = re.compile(
    r"\b(official\s+(music\s+)?(video|audio|lyric(al)?\s+video|visuali[sz]er)|full\s+(video|song|audio)|"
    r"lyric(al)?(\s+video)?|video\s+song|audio\s+song|music\s+video|hd|hq|[48]k(\s+video)?|visuali[sz]er)\b",
    re.I,
)
# Video titles that are several songs in one upload, not a song.
_COMPILATION = re.compile(
    r"\b(jukebox|non[\s-]?stop|full\s+album|collection|mashup|playlist|back\s*2\s*back|best\s+of|"
    r"hits|songs|\d+\s*(hours?|hrs?|minutes?|mins?))\b",
    re.I,
)
_FEAT_TAIL = re.compile(r"\s+(?:ft\.?|feat\.?|featuring)\s+.*$", re.I)
_LABEL_TAIL = re.compile(r"\s*\|.*$")


def clean_spotify_title(title: str) -> str:
    """'Song (feat. X) - Remastered 2011' -> 'Song'. Keeps a ' - Remix'/'Live' style suffix,
    since that is a different recording."""
    base, _, suffix = title.partition(" - ")
    base = re.sub(r"\(.*?\)|\[.*?\]", " ", base)
    if suffix and (saavn._words(suffix) & saavn.VARIANT_WORDS):
        base = f"{base} {suffix}"
    return re.sub(r"\s+", " ", base).strip() or title.strip()


def clean_youtube(title: str, channel: str) -> Tuple[str, str]:
    """A YouTube video title and channel -> (song title, artist or '').

    'Artist - Topic' channels (YouTube Music) give the artist; label channels like T-Series
    don't, so the title is left as 'Artist - Song' for the matcher to read both ways.
    """
    t = _LABEL_TAIL.sub("", title or "")
    t = re.sub(r"\(.*?\)|\[.*?\]|【.*?】", " ", t)
    t = re.sub(r"^\s*(lyrical|lyrics|video|audio)\s*[:|-]\s*", "", t, flags=re.I)
    t = _YT_NOISE.sub(" ", t)
    t = _FEAT_TAIL.sub("", t)
    t = re.sub(r"[\"“”]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -|:")
    artist = ""
    ch = (channel or "").strip()
    if ch.endswith(" - Topic"):
        artist = ch[: -len(" - Topic")].strip()
    elif ch.upper().endswith("VEVO") and len(ch) > 4:
        artist = re.sub(r"(?i)vevo$", "", ch).strip()
    return t or (title or "").strip(), artist


# --------------------------------------------------------------------------------------------
# Readers
# --------------------------------------------------------------------------------------------

async def read_spotify(session: aiohttp.ClientSession, kind: str, item_id: str) -> Source:
    url = f"https://open.spotify.com/embed/{kind}/{item_id}"
    try:
        async with session.get(url, headers={"User-Agent": BROWSER_UA}, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 404:
                raise ImportFailed(f"That Spotify {kind} doesn't exist or is private.")
            if resp.status != 200:
                raise ImportFailed("Spotify didn't answer. Try again in a minute.")
            html_text = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ImportFailed("Spotify didn't answer. Try again in a minute.")
    m = _NEXT_DATA.search(html_text)
    try:
        entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"] if m else None
    except (KeyError, TypeError, ValueError):
        entity = None
    if not isinstance(entity, dict):
        logger.warning(f"[Import] Spotify embed format changed or blocked for {kind}/{item_id}")
        raise ImportFailed(f"Couldn't read that Spotify {kind}. It may be private.")

    songs = []
    for t in entity.get("trackList") or []:
        title = str(t.get("title") or "").strip()
        if not title:
            continue
        artist = ", ".join(a.strip() for a in str(t.get("subtitle") or "").replace("\xa0", " ").split(",") if a.strip())
        dur = int(t.get("duration") or 0) // 1000
        songs.append(SourceSong(clean_spotify_title(title), artist, dur or None))
    note = ""
    if kind == "playlist" and len(songs) >= SPOTIFY_EMBED_CAP:
        note = f"Spotify only shares the first {SPOTIFY_EMBED_CAP} songs of a playlist."
    name = str(entity.get("name") or entity.get("title") or f"Spotify {kind}").strip()
    return Source(name=name[:100], songs=songs, note=note)


async def _yt_get(session: aiohttp.ClientSession, path: str, params: Dict[str, str]) -> Dict[str, Any]:
    try:
        async with session.get(f"{YT_API}/{path}", params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            data = await resp.json(content_type=None)
            if resp.status == 404:
                raise ImportFailed("That YouTube playlist is private or doesn't exist.")
            if resp.status != 200:
                reason = ""
                try:
                    reason = data["error"]["errors"][0]["reason"]
                except (KeyError, IndexError, TypeError):
                    pass
                logger.warning(f"[Import] YouTube API {path} HTTP {resp.status} ({reason})")
                if reason in ("playlistNotFound", "playlistItemsNotAccessible"):
                    raise ImportFailed("That YouTube playlist is private or doesn't exist.")
                raise ImportFailed("YouTube import isn't available right now. Try again later.")
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise ImportFailed("YouTube didn't answer. Try again in a minute.")


def _iso_seconds(value: str) -> Optional[int]:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s or None


async def read_youtube(session: aiohttp.ClientSession, list_id: str, api_key: str, limit: int) -> Source:
    if not api_key:
        raise ImportFailed("YouTube import isn't set up on this bot yet. Spotify and JioSaavn links work.")
    if list_id.startswith(("RD", "UL")) or list_id in ("LL", "WL", "LM"):
        raise ImportFailed("YouTube mixes and personal lists can't be imported. Use a public playlist or album.")

    meta = await _yt_get(session, "playlists", {"part": "snippet", "id": list_id, "key": api_key})
    items = meta.get("items") or []
    if not items:
        raise ImportFailed("That YouTube playlist is private or doesn't exist.")
    name = str(items[0].get("snippet", {}).get("title") or "YouTube playlist")
    name = re.sub(r"^Album\s*-\s*", "", name).strip()

    entries: List[Tuple[str, str, str]] = []  # (video id, title, channel)
    token = ""
    while len(entries) < limit:
        params = {"part": "snippet,contentDetails", "maxResults": "50", "playlistId": list_id, "key": api_key}
        if token:
            params["pageToken"] = token
        page = await _yt_get(session, "playlistItems", params)
        for it in page.get("items") or []:
            sn = it.get("snippet") or {}
            title = str(sn.get("title") or "")
            if title in ("Deleted video", "Private video") or not title:
                continue
            vid = str((it.get("contentDetails") or {}).get("videoId") or "")
            entries.append((vid, title, str(sn.get("videoOwnerChannelTitle") or "")))
        token = page.get("nextPageToken") or ""
        if not token:
            break
    entries = entries[:limit]

    durations: Dict[str, Optional[int]] = {}
    ids = [v for v, _, _ in entries if v]
    for i in range(0, len(ids), 50):
        data = await _yt_get(session, "videos", {"part": "contentDetails", "id": ",".join(ids[i:i + 50]), "key": api_key})
        for v in data.get("items") or []:
            durations[str(v.get("id"))] = _iso_seconds(str((v.get("contentDetails") or {}).get("duration") or ""))

    songs = []
    for vid, title, channel in entries:
        clean, artist = clean_youtube(title, channel)
        # Music videos often have intros and outros; only trust lengths from YouTube Music uploads.
        dur = durations.get(vid)
        skip = bool(_COMPILATION.search(title)) or bool(dur and dur > 15 * 60)
        songs.append(SourceSong(clean, artist, dur if artist else None, skip=skip))
    return Source(name=name[:100], songs=songs)


# --------------------------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------------------------

ProgressFn = Callable[[int, int], Awaitable[None]]


async def match_all(
    session: aiohttp.ClientSession,
    songs: List[SourceSong],
    on_progress: Optional[ProgressFn] = None,
) -> List[Optional[saavn.SaavnSong]]:
    """JioSaavn match for each song (None when there's no clean match), in the same order."""
    out: List[Optional[saavn.SaavnSong]] = [None] * len(songs)
    sem = asyncio.Semaphore(MATCH_CONCURRENCY)
    done = 0

    async def one(i: int, s: SourceSong) -> None:
        nonlocal done
        async with sem:
            try:
                if not s.skip:
                    out[i] = await saavn.match_track(session, s.title, s.artist, s.duration)
            except Exception as e:
                logger.debug(f"[Import] Match failed for '{s.label[:60]}': {e}")
        done += 1
        if on_progress:
            try:
                await on_progress(done, len(songs))
            except Exception:
                pass

    await asyncio.gather(*(one(i, s) for i, s in enumerate(songs)))
    return out


def song_row(song: saavn.SaavnSong) -> Dict[str, Any]:
    """A matched JioSaavn song as a playlist row (same keys as liked songs)."""
    return {
        "track_key": song.id,
        "title": song.title,
        "author": ", ".join(song.artists) or "Unknown Artist",
        "uri": song.perma_url,
        "artwork": song.image or None,
        "duration_seconds": song.duration,
    }


def playable_row(playable: Any) -> Dict[str, Any]:
    """A wavelink track as a playlist row."""
    return {
        "track_key": str(getattr(playable, "identifier", "") or getattr(playable, "uri", "")),
        "title": str(getattr(playable, "title", "") or "Unknown"),
        "author": str(getattr(playable, "author", "") or "Unknown Artist"),
        "uri": str(getattr(playable, "uri", "") or ""),
        "artwork": getattr(playable, "artwork", None),
        "duration_seconds": int((getattr(playable, "length", 0) or 0) // 1000),
    }
