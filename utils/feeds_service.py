import asyncio
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import discord
import httpx

from config import config
import hyperparams
from utils.ui import COLOR_DEFAULT, EMOJI_REPLY

logger = logging.getLogger("dexel.feeds")

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
ATOM_NS = "{http://www.w3.org/2005/Atom}"
SUBREDDIT_REGEX = re.compile(r"^[a-zA-Z0-9_]{2,32}$")


COLOR_REDDIT = discord.Color(0xFF4500)
COLOR_YOUTUBE = discord.Color(0xFF0000)
COLOR_GITHUB = discord.Color(0x24292E)

# Feed subscriptions a server may have (hyperparams.FEEDS_MAX_PER_GUILD).
FEED_LIMIT = hyperparams.FEEDS_MAX_PER_GUILD
GITHUB_REPO_SUBTYPES = ("releases", "commits", "tags", "wiki")


_shared_client: Optional[httpx.AsyncClient] = None


async def get_http_client() -> httpx.AsyncClient:
    """Returns or initializes a shared singleton HTTPX AsyncClient with connection pooling."""
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=30.0),
        )
    return _shared_client


async def close_http_client() -> None:
    """Closes the shared HTTPX client session during bot shutdown."""
    global _shared_client
    if _shared_client and not _shared_client.is_closed:
        await _shared_client.aclose()
        _shared_client = None


@dataclass
class RedditPost:
    id: str
    title: str
    author: str
    subreddit: str
    url: str
    permalink: str
    selftext: str
    score: int
    num_comments: int
    is_nsfw: bool
    is_spoiler: bool
    flair: Optional[str]
    front_media_url: Optional[str]
    is_video: bool
    created_utc: float


class RedditFeedService:
    """Service to fetch, parse, and format posts from Reddit feeds with OAuth and multi-source RSS fallbacks."""

    _access_token: Optional[str] = None
    _token_expires_at: float = 0.0
    _auth_lock: asyncio.Lock = asyncio.Lock()

    @staticmethod
    def clean_subreddit_name(subreddit: str) -> str:
        """Strips r/, /, whitespace, and converts to lowercase."""
        return subreddit.strip().lower().removeprefix("r/").removeprefix("/")

    @classmethod
    async def _get_auth_headers(cls) -> Dict[str, str]:
        """Obtains or reuses an active Reddit OAuth bearer token if client credentials exist."""
        headers = {"User-Agent": USER_AGENT}

        client_id = config.REDDIT_CLIENT_ID
        client_secret = config.REDDIT_CLIENT_SECRET

        if client_id and client_secret:
            now = time.time()
            if cls._access_token and now < cls._token_expires_at:
                headers["Authorization"] = f"Bearer {cls._access_token}"
                return headers

            async with cls._auth_lock:
                now = time.time()
                if cls._access_token and now < cls._token_expires_at:
                    headers["Authorization"] = f"Bearer {cls._access_token}"
                    return headers

                try:
                    auth = (client_id, client_secret)
                    client = await get_http_client()
                    resp = await client.post(
                        "https://www.reddit.com/api/v1/access_token",
                        auth=auth,
                        data={"grant_type": "client_credentials"},
                        headers={"User-Agent": "python:dexel-bot:v1.0 (by /u/dexel)"},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        cls._access_token = data.get("access_token")
                        expires_in = data.get("expires_in", 3600)
                        cls._token_expires_at = now + expires_in - 60
                        if cls._access_token:
                            headers["Authorization"] = f"Bearer {cls._access_token}"
                            logger.debug("Successfully refreshed Reddit OAuth client credentials token.")
                except Exception as e:
                    logger.warning(f"Failed to obtain Reddit OAuth token: {e}")

        return headers

    @classmethod
    async def validate_subreddit(cls, subreddit: str, strict: bool = False) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Validates if a subreddit name is syntactically valid and checks existence.
        Returns (is_valid, message, metadata_dict).
        When strict is True, an inconclusive probe (timeout, rate limit, 5xx) is rejected
        instead of being registered optimistically.
        """
        sub = cls.clean_subreddit_name(subreddit)
        if not sub or not SUBREDDIT_REGEX.match(sub):
            return False, f"Invalid subreddit name `{subreddit}`. Names must be 2-32 alphanumeric characters.", None

        # Probe subreddit existence
        try:
            client = await get_http_client()
            headers = await cls._get_auth_headers()
            probe_url = f"https://www.reddit.com/r/{sub}/about.json"
            resp = await client.get(probe_url, headers=headers)
            if resp.status_code == 200:
                data = resp.json().get("data", {})
                return True, f"Subreddit **r/{sub}** verified.", {
                    "name": sub,
                    "title": data.get("title", sub),
                    "over18": bool(data.get("over18", False)),
                    "icon_img": data.get("icon_img"),
                    "subscribers": data.get("subscribers", 0),
                }
            elif resp.status_code == 404:
                return False, f"Subreddit `r/{sub}` does not exist.", None
            elif resp.status_code == 403:
                return False, f"Subreddit `r/{sub}` is private or quarantined.", None
        except Exception as e:
            logger.debug(f"Subreddit existence probe failed for r/{sub}: {e}")

        if strict:
            return False, f"Subreddit `r/{sub}` could not be verified right now. Try again shortly.", None

        return True, f"Subreddit **r/{sub}** registered.", {
            "name": sub,
            "title": sub,
            "over18": False,
            "icon_img": None,
            "subscribers": 0,
        }

    @classmethod
    async def fetch_subreddit_posts(cls, subreddit: str, limit: int = 10) -> List[RedditPost]:
        """
        Fetches latest posts for r/{subreddit}.
        Uses OAuth JSON API if keys configured, else tries RSS and fallback gateways.
        """
        sub = cls.clean_subreddit_name(subreddit)

        # 1. Try OAuth JSON API if credentials exist
        if config.REDDIT_CLIENT_ID and config.REDDIT_CLIENT_SECRET:
            posts = await cls._fetch_via_oauth(sub, limit)
            if posts:
                return posts

        # 2. Try Direct RSS / Atom
        posts = await cls._fetch_via_rss(sub, limit)
        if posts:
            return posts

        # 3. Try RSS via Public Gateways
        posts = await cls._fetch_via_gateways(sub, limit)
        if posts:
            return posts

        return []

    @classmethod
    async def _fetch_via_oauth(cls, sub: str, limit: int) -> List[RedditPost]:
        """Fetch posts via https://oauth.reddit.com."""
        url = f"https://oauth.reddit.com/r/{sub}/new.json?limit={max(1, min(limit, 25))}"
        headers = await cls._get_auth_headers()
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                payload = resp.json()
                children = payload.get("data", {}).get("children", [])
                return cls._parse_json_children(children, sub)
        except Exception as e:
            logger.debug(f"OAuth fetch failed for r/{sub}: {e}")
        return []

    @classmethod
    async def _fetch_via_rss(cls, sub: str, limit: int) -> List[RedditPost]:
        """Fetch posts via direct Reddit Atom RSS endpoints."""
        urls = [
            f"https://www.reddit.com/r/{sub}/new/.rss",
            f"https://old.reddit.com/r/{sub}/new/.rss",
        ]
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }
        for url in urls:
            try:
                client = await get_http_client()
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200 and (resp.text.strip().startswith("<?xml") or "<feed" in resp.text):
                    return cls._parse_atom_xml(resp.text, sub, limit)
            except Exception as e:
                logger.debug(f"Direct RSS fetch failed ({url}): {e}")
        return []

    @classmethod
    async def _fetch_via_gateways(cls, sub: str, limit: int) -> List[RedditPost]:
        """Fetch posts via proxy gateways if direct Reddit calls are blocked."""
        target_rss = f"https://www.reddit.com/r/{sub}/new/.rss"
        gateways = [
            f"https://api.allorigins.win/raw?url={target_rss}",
            f"https://corsproxy.io/?url={target_rss}",
        ]
        headers = {"User-Agent": USER_AGENT}
        for g_url in gateways:
            try:
                client = await get_http_client()
                resp = await client.get(g_url, headers=headers)
                if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                    return cls._parse_atom_xml(resp.text, sub, limit)
            except Exception as e:
                logger.debug(f"Gateway fetch failed ({g_url}): {e}")
        return []

    @classmethod
    def _parse_json_children(cls, children: List[Dict[str, Any]], sub: str) -> List[RedditPost]:
        posts: List[RedditPost] = []
        for child in children:
            data = child.get("data", {})
            post_id = data.get("id")
            if not post_id:
                continue

            front_media = cls._extract_front_media(data)
            raw_title = data.get("title", "Untitled Post")
            clean_title = html.unescape(raw_title)

            raw_selftext = (data.get("selftext") or "").strip()
            clean_selftext = html.unescape(raw_selftext)
            if len(clean_selftext) > 300:
                clean_selftext = clean_selftext[:297] + "..."

            permalink = data.get("permalink", "")
            full_permalink = f"https://reddit.com{permalink}" if permalink.startswith("/") else permalink or data.get("url", "")

            posts.append(
                RedditPost(
                    id=post_id,
                    title=clean_title,
                    author=data.get("author", "[deleted]"),
                    subreddit=data.get("subreddit", sub),
                    url=data.get("url", full_permalink),
                    permalink=full_permalink,
                    selftext=clean_selftext,
                    score=data.get("score", 0),
                    num_comments=data.get("num_comments", 0),
                    is_nsfw=bool(data.get("over_18", False)),
                    is_spoiler=bool(data.get("spoiler", False)),
                    flair=data.get("link_flair_text"),
                    front_media_url=front_media,
                    is_video=bool(data.get("is_video", False)),
                    created_utc=float(data.get("created_utc", 0.0)),
                )
            )
        return posts

    @classmethod
    def _parse_atom_xml(cls, xml_text: str, sub: str, limit: int) -> List[RedditPost]:
        posts: List[RedditPost] = []
        try:
            root = ET.fromstring(xml_text)
            entries = root.findall(f"{ATOM_NS}entry")
            for entry in entries[:limit]:
                id_elem = entry.find(f"{ATOM_NS}id")
                raw_id = id_elem.text if id_elem is not None else ""
                post_id = raw_id.split("_")[-1] if "_" in raw_id else raw_id
                if not post_id:
                    continue

                title_elem = entry.find(f"{ATOM_NS}title")
                raw_title = title_elem.text if title_elem is not None else "Untitled Post"
                clean_title = html.unescape(raw_title)

                link_elem = entry.find(f"{ATOM_NS}link")
                permalink = link_elem.attrib.get("href", "") if link_elem is not None else ""

                author_elem = entry.find(f"{ATOM_NS}author/{ATOM_NS}name")
                author_raw = author_elem.text if author_elem is not None else "/u/[deleted]"
                author = author_raw.replace("/u/", "")

                content_elem = entry.find(f"{ATOM_NS}content")
                content_html = content_elem.text if content_elem is not None else ""

                front_media = None
                img_match = re.search(r'href="([^"]+\.(?:jpg|jpeg|png|gif|webp))"', content_html, re.IGNORECASE)
                if img_match:
                    front_media = img_match.group(1)

                is_nsfw = "nsfw" in clean_title.lower() or "over 18" in content_html.lower()
                is_spoiler = "spoiler" in clean_title.lower()

                posts.append(
                    RedditPost(
                        id=post_id,
                        title=clean_title,
                        author=author,
                        subreddit=sub,
                        url=permalink,
                        permalink=permalink,
                        selftext="",
                        score=0,
                        num_comments=0,
                        is_nsfw=is_nsfw,
                        is_spoiler=is_spoiler,
                        flair=None,
                        front_media_url=front_media,
                        is_video=False,
                        created_utc=0.0,
                    )
                )
        except Exception as e:
            logger.warning(f"Error parsing Reddit Atom XML: {e}")

        return posts

    @classmethod
    def _extract_front_media(cls, data: Dict[str, Any]) -> Optional[str]:
        """Extracts best-quality image or thumbnail from Reddit post JSON data."""
        url = data.get("url", "")
        if any(url.lower().endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp")):
            return url

        if data.get("post_hint") == "image" and url:
            return url

        # Check preview images
        preview = data.get("preview", {})
        images = preview.get("images", [])
        if images:
            source = images[0].get("source", {})
            raw_url = source.get("url")
            if raw_url:
                return html.unescape(raw_url)

        # Check gallery metadata
        media_metadata = data.get("media_metadata")
        if isinstance(media_metadata, dict) and media_metadata:
            for item in media_metadata.values():
                if isinstance(item, dict) and item.get("status") == "valid":
                    s_dict = item.get("s", {})
                    g_url = s_dict.get("u") or s_dict.get("gif")
                    if g_url:
                        return html.unescape(g_url)

        thumb = data.get("thumbnail", "")
        if thumb.startswith("http://") or thumb.startswith("https://"):
            return thumb

        return None

    @classmethod
    def format_post_message(
        cls,
        post: RedditPost,
        custom_message: Optional[str] = None,
        ping_role_id: Optional[int] = None,
        channel_is_nsfw: bool = False,
        is_test: bool = False,
    ) -> Tuple[Optional[str], Optional[discord.Embed], Optional[discord.ui.View]]:
        """Builds Discord message content, Embed, and View for a Reddit post."""
        # Suppress NSFW posts in non-NSFW channels to avoid spamming "post hidden" alerts
        if post.is_nsfw and not channel_is_nsfw:
            return None, None, None

        role_mention = ""
        if ping_role_id:
            role_mention = f"<@&{ping_role_id}>" if not is_test else "@Role"

        content: Optional[str] = None
        if custom_message:
            text = custom_message
            text = text.replace("{title}", post.title)
            text = text.replace("{author}", f"u/{post.author}")
            text = text.replace("{subreddit}", f"r/{post.subreddit}")
            text = text.replace("{url}", post.permalink)
            text = text.replace("{score}", f"{post.score:,}")
            text = text.replace("{role}", role_mention)
            content = text.strip() or None
        elif ping_role_id:
            content = role_mention

        title = post.title
        if post.is_spoiler:
            title = f"||{title}||"

        embed = discord.Embed(
            title=title[:250],
            url=post.permalink,
            color=COLOR_REDDIT,
        )

        flair_tag = f" `[{post.flair}]`" if post.flair else ""
        nsfw_tag = " `[NSFW]`" if post.is_nsfw else ""
        spoiler_tag = " `[SPOILER]`" if post.is_spoiler else ""
        header = f"[**r/{post.subreddit}**](https://reddit.com/r/{post.subreddit}){flair_tag}{nsfw_tag}{spoiler_tag} • Posted by [u/{post.author}](https://reddit.com/user/{post.author})"

        desc_parts = [header]
        if post.selftext:
            preview_text = post.selftext
            if post.is_spoiler:
                preview_text = f"||{preview_text}||"
            desc_parts.append(f"\n{preview_text}")

        embed.description = "\n".join(desc_parts)

        if post.front_media_url:
            embed.set_image(url=post.front_media_url)

        footer_text = f"{post.score:,} upvotes • {post.num_comments:,} comments" if post.score or post.num_comments else f"Reddit • r/{post.subreddit}"
        if is_test:
            footer_text += " • [Test Post]"
        embed.set_footer(text=footer_text)

        return content, embed, None


# =====================================================================
# YOUTUBE FEED SERVICE & PARSER
# =====================================================================

YT_ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_SCHEMA_NS = "{http://www.youtube.com/xml/schemas/2015}"
YT_MEDIA_NS = "{http://search.yahoo.com/mrss/}"


@dataclass
class YouTubeVideo:
    id: str
    channel_id: str
    channel_title: str
    title: str
    url: str
    thumbnail_url: Optional[str]
    description: str
    published_at: str


class YouTubeFeedService:
    """Service to resolve YouTube channels and parse video feeds with zero API quota."""

    _channel_title_cache: Dict[str, str] = {}

    @classmethod
    def get_cached_title(cls, channel_id: str) -> Optional[str]:
        """Returns cached human-readable channel title if known."""
        return cls._channel_title_cache.get(channel_id)

    @classmethod
    async def resolve_channel(cls, query: str, strict: bool = False) -> Tuple[bool, str, Optional[str], Optional[str]]:
        """
        Resolves a user-provided channel query (handle, channel URL, or channel ID) to (channel_id, channel_title).
        Returns (success, message, channel_id, channel_title).
        When strict is True, a channel ID whose feed cannot be fetched is rejected rather than assumed valid.
        """
        raw = query.strip()
        if not raw:
            return False, "Please enter a YouTube channel URL, handle (e.g. `@MrBeast`), or Channel ID.", None, None

        # 1. Direct Channel ID (UC...)
        if raw.startswith("UC") and len(raw) == 24 and "/" not in raw and " " not in raw:
            videos = await cls.fetch_channel_videos(raw, limit=1)
            if strict and not videos and raw not in cls._channel_title_cache:
                return False, f"YouTube channel `{raw}` could not be verified right now. Check the ID or try again shortly.", None, None
            title = videos[0].channel_title if videos else cls._channel_title_cache.get(raw, f"Channel {raw}")
            cls._channel_title_cache[raw] = title
            return True, f"Found channel: **[{title}](https://youtube.com/channel/{raw})**", raw, title

        # 2. Extract UC ID from URL
        ch_match = re.search(r"youtube\.com/channel/(UC[\w-]{22})", raw)
        if ch_match:
            ch_id = ch_match.group(1)
            videos = await cls.fetch_channel_videos(ch_id, limit=1)
            if strict and not videos and ch_id not in cls._channel_title_cache:
                return False, f"YouTube channel `{ch_id}` could not be verified right now. Check the URL or try again shortly.", None, None
            title = videos[0].channel_title if videos else cls._channel_title_cache.get(ch_id, f"Channel {ch_id}")
            cls._channel_title_cache[ch_id] = title
            return True, f"Found channel: **[{title}](https://youtube.com/channel/{ch_id})**", ch_id, title

        # 3. Extract @handle from URL or plain string
        handle_match = re.search(r"youtube\.com/@([\w.-]+)", raw)
        if handle_match:
            handle = handle_match.group(1)
        elif raw.startswith("@"):
            handle = raw[1:].strip()
        elif "/" not in raw and " " not in raw:
            handle = raw
        else:
            handle = raw.rstrip("/").split("/")[-1].removeprefix("@")

        # 4. Scrape Channel Page to extract canonical Channel ID
        page_url = f"https://www.youtube.com/@{handle}"
        headers = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}

        try:
            client = await get_http_client()
            resp = await client.get(page_url, headers=headers)
            if resp.status_code == 200:
                text = resp.text
                id_match = (
                    re.search(r'itemprop="channelId"\s+content="(UC[\w-]{22})"', text)
                    or re.search(r'<link\s+rel="canonical"\s+href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', text)
                    or re.search(r'"channelId":"(UC[\w-]{22})"', text)
                    or re.search(r'"externalId":"(UC[\w-]{22})"', text)
                )
                title_match = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', text)
                channel_title = html.unescape(title_match.group(1)) if title_match else f"@{handle}"

                if id_match:
                    channel_id = id_match.group(1)
                    cls._channel_title_cache[channel_id] = channel_title
                    return True, f"Found channel: **[{channel_title}](https://youtube.com/channel/{channel_id})**", channel_id, channel_title
            elif resp.status_code == 404:
                return False, f"YouTube channel `@{handle}` could not be found.", None, None
        except Exception as e:
            logger.warning(f"Error resolving YouTube handle @{handle}: {e}")

        # Fallback: Check if raw input might be a username
        user_url = f"https://www.youtube.com/feeds/videos.xml?user={handle}"
        try:
            client = await get_http_client()
            r = await client.get(user_url, headers={"User-Agent": USER_AGENT})
            if r.status_code == 200 and "<entry" in r.text:
                root = ET.fromstring(r.text)
                ch_title = root.find(f"{YT_ATOM_NS}title").text or handle
                entry = root.find(f"{YT_ATOM_NS}entry")
                if entry is not None:
                    cid_elem = entry.find(f"{YT_SCHEMA_NS}channelId")
                    if cid_elem is not None and cid_elem.text:
                        cid = cid_elem.text
                        cls._channel_title_cache[cid] = ch_title
                        return True, f"Found channel: **[{ch_title}](https://youtube.com/channel/{cid})**", cid, ch_title
        except Exception:
            pass

        return False, f"Could not find a YouTube channel matching `{raw}`. Please check the URL or handle.", None, None

    @classmethod
    async def fetch_channel_videos(cls, channel_id: str, limit: int = 5) -> List[YouTubeVideo]:
        """Fetches the latest videos uploaded by a YouTube channel via official Atom XML feed."""
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }

        # 1. Try direct fetch
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                return cls._parse_youtube_atom(resp.text, channel_id, limit)
        except Exception as e:
            logger.debug(f"Direct YouTube XML fetch failed for {channel_id}: {e}")

        # 2. Try Gateway fallback
        gateway_url = f"https://api.allorigins.win/raw?url={url}"
        try:
            client = await get_http_client()
            resp = await client.get(gateway_url, headers={"User-Agent": USER_AGENT})
            if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                return cls._parse_youtube_atom(resp.text, channel_id, limit)
        except Exception as e:
            logger.debug(f"Gateway YouTube XML fetch failed for {channel_id}: {e}")

        return []

    @classmethod
    def _parse_youtube_atom(cls, xml_text: str, channel_id: str, limit: int) -> List[YouTubeVideo]:
        videos: List[YouTubeVideo] = []
        try:
            root = ET.fromstring(xml_text)
            ch_title_elem = root.find(f"{YT_ATOM_NS}title")
            channel_title = html.unescape(ch_title_elem.text) if ch_title_elem is not None and ch_title_elem.text else "YouTube Channel"
            cls._channel_title_cache[channel_id] = channel_title

            entries = root.findall(f"{YT_ATOM_NS}entry")
            for entry in entries[:limit]:
                vid_elem = entry.find(f"{YT_SCHEMA_NS}videoId")
                vid_id = vid_elem.text if vid_elem is not None else ""
                if not vid_id:
                    continue

                title_elem = entry.find(f"{YT_ATOM_NS}title")
                raw_title = title_elem.text if title_elem is not None else "Untitled Video"
                clean_title = html.unescape(raw_title)

                link_elem = entry.find(f"{YT_ATOM_NS}link")
                url = link_elem.attrib.get("href", f"https://www.youtube.com/watch?v={vid_id}") if link_elem is not None else f"https://www.youtube.com/watch?v={vid_id}"

                pub_elem = entry.find(f"{YT_ATOM_NS}published")
                published_at = pub_elem.text if pub_elem is not None else ""

                desc = ""
                thumb = None
                media_group = entry.find(f"{YT_MEDIA_NS}group")
                if media_group is not None:
                    desc_elem = media_group.find(f"{YT_MEDIA_NS}description")
                    if desc_elem is not None and desc_elem.text:
                        desc = html.unescape(desc_elem.text.strip())
                    thumb_elem = media_group.find(f"{YT_MEDIA_NS}thumbnail")
                    if thumb_elem is not None:
                        thumb = thumb_elem.attrib.get("url")

                if not thumb:
                    thumb = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"

                if len(desc) > 250:
                    desc = desc[:247] + "..."

                videos.append(
                    YouTubeVideo(
                        id=vid_id,
                        channel_id=channel_id,
                        channel_title=channel_title,
                        title=clean_title,
                        url=url,
                        thumbnail_url=thumb,
                        description=desc,
                        published_at=published_at,
                    )
                )
        except Exception as e:
            logger.warning(f"Error parsing YouTube Atom XML: {e}")

        return videos

    @classmethod
    def format_video_message(
        cls,
        video: YouTubeVideo,
        custom_message: Optional[str] = None,
        ping_role_id: Optional[int] = None,
        is_test: bool = False,
    ) -> Tuple[str, Optional[discord.Embed]]:
        """Formats the announcement message and optional embed for a new YouTube video."""
        role_mention = ""
        if ping_role_id:
            role_mention = f"<@&{ping_role_id}>" if not is_test else "@Role"

        if custom_message:
            text = custom_message
            text = text.replace("{title}", video.title)
            text = text.replace("{channel}", video.channel_title)
            text = text.replace("{author}", video.channel_title)
            text = text.replace("{url}", video.url)
            text = text.replace("{role}", role_mention)
            content = text.strip()
        else:
            role_prefix = f"{role_mention}\n" if role_mention else ""
            test_tag = " `[Test Video]`" if is_test else ""
            content = f"{role_prefix}**[{video.channel_title}](https://youtube.com/channel/{video.channel_id})** uploaded a new video{test_tag}\n**[{video.title}]({video.url})**\n{video.url}"

        return content, None


# =====================================================================
# GITHUB FEED SERVICE & PARSER
# =====================================================================

GITHUB_ATOM_NS = "{http://www.w3.org/2005/Atom}"
GITHUB_MEDIA_NS = "{http://search.yahoo.com/mrss/}"
GITHUB_LOGO_URL = "https://github.githubassets.com/assets/GitHub-Mark-ea2971cee799.png"
REPO_REGEX = re.compile(r"^[a-zA-Z0-9_.-]+$")
USER_REGEX = re.compile(r"^[a-zA-Z0-9-]{1,39}$")


@dataclass
class GitHubFeedItem:
    id: str
    feed_type: str  # "github_repo" or "github_user"
    source_id: str  # "owner/repo" or "username"
    subtype: str  # "releases", "commits", "tags", "wiki", "activity"
    title: str
    author: str
    author_avatar: Optional[str]
    url: str
    content_summary: str
    published_at: str
    tag_name: Optional[str] = None


class GitHubFeedService:
    """Service to parse and format GitHub repository and user feeds with zero API quota."""

    @classmethod
    def clean_repo_name(cls, query: str) -> Tuple[Optional[str], Optional[str]]:
        """Extracts (owner, repo) from URL or 'owner/repo' strings."""
        raw = query.strip()
        if not raw:
            return None, None

        # Strip URL prefix if present
        raw = raw.removeprefix("https://github.com/").removeprefix("http://github.com/")
        raw = raw.removeprefix("github.com/").strip("/")

        # Strip trailing actions (.git, /releases, /commits, /tags, /wiki)
        parts = [p for p in raw.split("/") if p]
        if len(parts) >= 2:
            owner = parts[0]
            repo = parts[1].removesuffix(".git")
            if REPO_REGEX.match(owner) and REPO_REGEX.match(repo):
                return owner, repo

        return None, None

    @classmethod
    def clean_username(cls, query: str) -> Optional[str]:
        """Extracts username from '@username' or profile URLs."""
        raw = query.strip().removeprefix("@")
        raw = raw.removeprefix("https://github.com/").removeprefix("http://github.com/")
        raw = raw.removeprefix("github.com/").strip("/").split("/")[0]
        if raw and USER_REGEX.match(raw):
            return raw
        return None

    @classmethod
    def html_to_discord_markdown(cls, raw_html: str, max_chars: int = 1200) -> str:
        """Converts raw HTML changelog/content from Atom feeds into clean Discord markdown."""
        if not raw_html:
            return ""

        text = raw_html
        # Replace headings
        text = re.sub(r"<h[1-6][^>]*>(.*?)</h[1-6]>", r"\n**\1**\n", text, flags=re.DOTALL | re.IGNORECASE)
        # Replace list items
        text = re.sub(r"<li[^>]*>(.*?)</li>", r"\n• \1", text, flags=re.DOTALL | re.IGNORECASE)
        # Replace code blocks (preserve inner content lines)
        text = re.sub(
            r"<pre[^>]*><code[^>]*>(.*?)</code></pre>",
            lambda m: f"\n```\n{m.group(1).strip()}\n```\n",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        text = re.sub(r"<code[^>]*>(.*?)</code>", r"`\1`", text, flags=re.DOTALL | re.IGNORECASE)
        # Replace links
        text = re.sub(r"<a[^>]*href=[\"\x27](.*?)[\"\x27][^>]*>(.*?)</a>", r"[\2](\1)", text, flags=re.DOTALL | re.IGNORECASE)
        # Paragraphs and line breaks
        text = re.sub(r"<p[^>]*>", "\n\n", text, flags=re.IGNORECASE)
        text = re.sub(r"</p>", "", text, flags=re.IGNORECASE)
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        # Bold and Italic
        text = re.sub(r"<(b|strong)[^>]*>(.*?)</\1>", r"**\2**", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<(i|em)[^>]*>(.*?)</\1>", r"*\2*", text, flags=re.DOTALL | re.IGNORECASE)
        # Strip remaining tags
        text = re.sub(r"<[^>]+>", "", text)
        # Unescape HTML entities
        text = html.unescape(text)

        lines = text.split("\n")
        in_code_block = False
        clean_lines = []
        for line in lines:
            if "```" in line:
                in_code_block = not in_code_block
                clean_lines.append(line.strip())
            elif in_code_block:
                clean_lines.append(line)
            else:
                clean_lines.append(line.strip())
        clean_text = "\n".join(clean_lines).strip()
        clean_text = re.sub(r"\n{3,}", "\n\n", clean_text)

        if len(clean_text) > max_chars:
            clean_text = clean_text[: max_chars - 3] + "..."

        return clean_text

    @classmethod
    async def validate_repo(
        cls, owner: str, repo: str, subtype: str = "releases", strict: bool = False
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Validates if a GitHub repository and its feed endpoint are accessible."""
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }
        url = f"https://github.com/{owner}/{repo}/{subtype}.atom"
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return True, f"Repository **{owner}/{repo}** ({subtype}) verified.", {
                    "owner": owner,
                    "repo": repo,
                    "subtype": subtype,
                }
            elif resp.status_code == 404:
                commits_resp = await client.get(f"https://github.com/{owner}/{repo}/commits.atom", headers=headers)
                if commits_resp.status_code == 200:
                    return True, f"Repository **{owner}/{repo}** verified (no releases yet, but feed is ready).", {
                        "owner": owner,
                        "repo": repo,
                        "subtype": subtype,
                    }
                return False, f"GitHub repository `{owner}/{repo}` not found or is private.", None
        except Exception as e:
            logger.debug(f"Repo validation failed for {owner}/{repo}: {e}")

        if strict:
            return False, f"GitHub repository `{owner}/{repo}` could not be verified right now. Try again shortly.", None

        # Fallback acceptance if network blip but syntax is valid
        return True, f"Repository **{owner}/{repo}** registered.", {
            "owner": owner,
            "repo": repo,
            "subtype": subtype,
        }

    @classmethod
    async def validate_user(cls, username: str, strict: bool = False) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Validates if a GitHub user exists and has a public activity feed."""
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }
        url = f"https://github.com/{username}.atom"
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return True, f"GitHub User **@{username}** verified.", {"username": username}
            elif resp.status_code == 404:
                return False, f"GitHub user `@{username}` not found.", None
        except Exception as e:
            logger.debug(f"User validation failed for {username}: {e}")

        if strict:
            return False, f"GitHub user `@{username}` could not be verified right now. Try again shortly.", None

        return True, f"GitHub User **@{username}** registered.", {"username": username}

    @classmethod
    async def fetch_repo_feed(
        cls, owner: str, repo: str, subtype: str = "releases", limit: int = 10
    ) -> List[GitHubFeedItem]:
        """Fetches and parses Atom feed for a repository (releases, commits, tags, or wiki)."""
        url = f"https://github.com/{owner}/{repo}/{subtype}.atom"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }

        # 1. Direct Fetch
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                return cls._parse_github_atom(resp.text, feed_type="github_repo", source_id=f"{owner}/{repo}", subtype=subtype, limit=limit)
        except Exception as e:
            logger.debug(f"Direct GitHub XML fetch failed for {owner}/{repo}/{subtype}: {e}")

        # 2. Gateway fallback
        gateways = [
            f"https://api.allorigins.win/raw?url={url}",
            f"https://corsproxy.io/?url={url}",
        ]
        for g_url in gateways:
            try:
                client = await get_http_client()
                resp = await client.get(g_url, headers=headers)
                if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                    return cls._parse_github_atom(resp.text, feed_type="github_repo", source_id=f"{owner}/{repo}", subtype=subtype, limit=limit)
            except Exception as e:
                logger.debug(f"Gateway GitHub XML fetch failed ({g_url}): {e}")

        return []

    @classmethod
    async def fetch_user_feed(cls, username: str, limit: int = 10) -> List[GitHubFeedItem]:
        """Fetches and parses the public activity Atom feed for a GitHub user."""
        url = f"https://github.com/{username}.atom"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
        }

        # 1. Direct Fetch
        try:
            client = await get_http_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                return cls._parse_github_atom(resp.text, feed_type="github_user", source_id=username, subtype="activity", limit=limit)
        except Exception as e:
            logger.debug(f"Direct GitHub User XML fetch failed for {username}: {e}")

        # 2. Gateway fallback
        gateways = [
            f"https://api.allorigins.win/raw?url={url}",
            f"https://corsproxy.io/?url={url}",
        ]
        for g_url in gateways:
            try:
                client = await get_http_client()
                resp = await client.get(g_url, headers=headers)
                if resp.status_code == 200 and ("<feed" in resp.text or "<entry" in resp.text):
                    return cls._parse_github_atom(resp.text, feed_type="github_user", source_id=username, subtype="activity", limit=limit)
            except Exception as e:
                logger.debug(f"Gateway GitHub User XML fetch failed ({g_url}): {e}")

        return []

    @classmethod
    def _parse_github_atom(
        cls, xml_text: str, feed_type: str, source_id: str, subtype: str, limit: int
    ) -> List[GitHubFeedItem]:
        items: List[GitHubFeedItem] = []
        try:
            root = ET.fromstring(xml_text)
            entries = root.findall(f"{GITHUB_ATOM_NS}entry")
            for entry in entries[:limit]:
                id_elem = entry.find(f"{GITHUB_ATOM_NS}id")
                raw_id = id_elem.text.strip() if id_elem is not None and id_elem.text else ""
                if not raw_id:
                    continue

                # Ensure ID length safety for DB post_id
                item_id = raw_id if len(raw_id) <= 120 else raw_id[-120:]

                title_elem = entry.find(f"{GITHUB_ATOM_NS}title")
                raw_title = " ".join((title_elem.text or "").split()) if title_elem is not None else "GitHub Update"
                title = html.unescape(raw_title)

                link_elem = entry.find(f"{GITHUB_ATOM_NS}link")
                url = link_elem.attrib.get("href", "") if link_elem is not None else ""

                author_elem = entry.find(f"{GITHUB_ATOM_NS}author/{GITHUB_ATOM_NS}name")
                author = author_elem.text.strip() if author_elem is not None and author_elem.text else source_id

                pub_elem = entry.find(f"{GITHUB_ATOM_NS}updated")
                if pub_elem is None:
                    pub_elem = entry.find(f"{GITHUB_ATOM_NS}published")
                published_at = pub_elem.text if pub_elem is not None and pub_elem.text else ""

                thumb_elem = entry.find(f"{GITHUB_MEDIA_NS}thumbnail")
                author_avatar = thumb_elem.attrib.get("url") if thumb_elem is not None else None

                content_elem = entry.find(f"{GITHUB_ATOM_NS}content")
                raw_content = content_elem.text if content_elem is not None and content_elem.text else ""
                summary = cls.html_to_discord_markdown(raw_content)

                # Extract tag or version if applicable
                tag_name = None
                if "/releases/tag/" in url:
                    tag_name = url.split("/releases/tag/")[-1]
                elif "/tree/" in url:
                    tag_name = url.split("/tree/")[-1]

                items.append(
                    GitHubFeedItem(
                        id=item_id,
                        feed_type=feed_type,
                        source_id=source_id,
                        subtype=subtype,
                        title=title,
                        author=author,
                        author_avatar=author_avatar,
                        url=url,
                        content_summary=summary,
                        published_at=published_at,
                        tag_name=tag_name,
                    )
                )
        except Exception as e:
            logger.warning(f"Error parsing GitHub Atom XML ({feed_type}:{source_id}): {e}")

        return items

    @classmethod
    def format_github_message(
        cls,
        item: GitHubFeedItem,
        custom_message: Optional[str] = None,
        ping_role_id: Optional[int] = None,
        is_test: bool = False,
    ) -> Tuple[Optional[str], Optional[discord.Embed], Optional[discord.ui.View]]:
        """Builds Discord message content, rich Embed, and optional View for a GitHub feed item."""
        role_mention = ""
        if ping_role_id:
            role_mention = f"<@&{ping_role_id}>" if not is_test else "@Role"

        # 1. Custom template support
        content: Optional[str] = None
        if custom_message:
            text = custom_message
            text = text.replace("{title}", item.title)
            text = text.replace("{repo}", item.source_id)
            text = text.replace("{user}", item.source_id)
            text = text.replace("{author}", item.author)
            text = text.replace("{url}", item.url)
            text = text.replace("{tag}", item.tag_name or item.title)
            text = text.replace("{version}", item.tag_name or item.title)
            text = text.replace("{event}", item.subtype.capitalize())
            text = text.replace("{role}", role_mention)
            content = text.strip() or None
        elif ping_role_id:
            content = role_mention

        # 2. Subtype badges and headers
        subtype_badge = {
            "releases": "Release",
            "commits": "Commit",
            "tags": "Tag",
            "wiki": "Wiki Edit",
            "activity": "User Activity",
        }.get(item.subtype, "GitHub")

        embed = discord.Embed(
            title=f"[{subtype_badge}] {item.title[:240]}",
            url=item.url or f"https://github.com/{item.source_id}",
            color=COLOR_GITHUB,
        )

        author_name = f"{item.source_id} • by @{item.author}" if item.feed_type == "github_repo" else f"@{item.author}"
        embed.set_author(
            name=author_name[:256],
            url=f"https://github.com/{item.author}",
            icon_url=item.author_avatar or GITHUB_LOGO_URL,
        )

        desc_parts = []
        if item.content_summary:
            desc_parts.append(item.content_summary)
        elif item.tag_name:
            desc_parts.append(f"Tag: `{item.tag_name}`")

        if desc_parts:
            embed.description = "\n".join(desc_parts)[:4000]

        footer_text = f"GitHub • {item.source_id}"
        if is_test:
            footer_text += " • [Test Post]"
        embed.set_footer(text=footer_text[:2048], icon_url=GITHUB_LOGO_URL)

        # 3. Action Link Button
        view = None
        if item.url and len(item.url) <= 512:
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(
                    label="View on GitHub",
                    url=item.url,
                    style=discord.ButtonStyle.link,
                )
            )

        return content, embed, view




def split_github_repo_source(source_id: str) -> Tuple[str, str]:
    """Splits a stored github_repo source ('owner/repo[:subtype]') into (repo_path, subtype)."""
    if ":" in source_id:
        repo_path, subtype = source_id.split(":", 1)
        return repo_path, (subtype if subtype in GITHUB_REPO_SUBTYPES else "releases")
    return source_id, "releases"


async def seed_existing_items(db: Any, feed_id: int, feed_type: str, source_id: str) -> None:
    """
    Marks the source's current items as seen so only future updates are delivered.
    Best-effort: failures are logged and never block feed creation.
    """
    try:
        ids: List[str] = []
        if feed_type == "youtube":
            ids = [v.id for v in await YouTubeFeedService.fetch_channel_videos(source_id, limit=5)]
        elif feed_type == "reddit":
            ids = [p.id for p in await RedditFeedService.fetch_subreddit_posts(source_id, limit=10)]
        elif feed_type in ("github", "github_repo"):
            repo_path, subtype = split_github_repo_source(source_id)
            owner, repo = repo_path.split("/", 1)
            ids = [it.id for it in await GitHubFeedService.fetch_repo_feed(owner, repo, subtype=subtype, limit=10)]
        elif feed_type == "github_user":
            ids = [it.id for it in await GitHubFeedService.fetch_user_feed(source_id, limit=10)]
        if ids:
            await db.mark_posts_seen(feed_id, ids)
    except Exception as e:
        logger.warning(f"Failed to seed existing items for feed {feed_id}: {e}")


# =====================================================================
# Shared add/remove services (slash panel and AI actions)
# =====================================================================

FEED_PLATFORMS = ("reddit", "youtube", "github_repo", "github_user")
MSG_FEED_DUPLICATE = "This source is already subscribed in that channel."
MSG_FEED_PING_DENIED = "You can't ping that role yourself, so a feed can't ping it either."


def feed_quota_message(max_feeds: int) -> str:
    """Why no new feed fits."""
    return f"All {max_feeds} feeds are in use. Delete one to add another."


async def resolve_feed_source(
    feed_type: str,
    raw: str,
    *,
    github_subtype: Optional[str] = None,
    strict: bool = True,
) -> Tuple[bool, str, str, str, str]:
    """
    Validates and normalizes a feed source. Returns (ok, error, final_type, source_id, title).
    ``strict`` rejects inconclusive probes (timeouts, rate limits) instead of accepting them.
    """
    ftype = (feed_type or "").lower().strip()
    raw_source = (raw or "").strip()

    if ftype == "reddit":
        clean_sub = RedditFeedService.clean_subreddit_name(raw_source)
        is_valid, msg, _ = await RedditFeedService.validate_subreddit(clean_sub, strict=strict)
        if not is_valid:
            return False, msg, "", "", ""
        return True, "", "reddit", clean_sub, f"r/{clean_sub}"

    if ftype == "youtube":
        success, msg, ch_id, ch_title = await YouTubeFeedService.resolve_channel(raw_source, strict=strict)
        if not success or not ch_id:
            return False, msg, "", "", ""
        return True, "", "youtube", ch_id, ch_title or ch_id

    if ftype in ("github", "github_repo"):
        subtype = (github_subtype or "releases").strip().lower()
        repo_query = raw_source
        if ":" in repo_query:
            head, tail = repo_query.rsplit(":", 1)
            if tail.strip().lower() in GITHUB_REPO_SUBTYPES:
                repo_query, subtype = head, tail.strip().lower()
        if subtype not in GITHUB_REPO_SUBTYPES:
            subtype = "releases"
        owner, repo = GitHubFeedService.clean_repo_name(repo_query)
        if not owner or not repo:
            return False, "Please provide a valid repository in the format `owner/repo` or full GitHub URL.", "", "", ""
        is_valid, msg, _ = await GitHubFeedService.validate_repo(owner, repo, subtype=subtype, strict=strict)
        if not is_valid:
            return False, msg, "", "", ""
        return True, "", "github_repo", f"{owner}/{repo}:{subtype}", f"{owner}/{repo} ({subtype})"

    if ftype == "github_user":
        clean_user = GitHubFeedService.clean_username(raw_source)
        if not clean_user:
            return False, "Please provide a valid GitHub username.", "", "", ""
        is_valid, msg, _ = await GitHubFeedService.validate_user(clean_user, strict=strict)
        if not is_valid:
            return False, msg, "", "", ""
        return True, "", "github_user", clean_user, f"@{clean_user}"

    return False, f"Unsupported feed platform: {ftype or 'none'}", "", "", ""


def feed_source_url(feed_type: str, source_id: str) -> str:
    if feed_type == "reddit":
        return f"https://reddit.com/r/{source_id}"
    if feed_type == "youtube":
        return f"https://youtube.com/channel/{source_id}"
    if feed_type in ("github", "github_repo"):
        return f"https://github.com/{split_github_repo_source(source_id)[0]}"
    if feed_type == "github_user":
        return f"https://github.com/{source_id}"
    return ""


def check_feed_target(guild: Any, actor: Any, channel: Any, ping_role: Any = None) -> Optional[str]:
    """Why a feed can't post to ``channel`` (or ping ``ping_role``) for ``actor``, or None."""
    from utils.mentions import can_mention_role

    if channel is None or not isinstance(channel, (discord.TextChannel, discord.NewsChannel)) or channel.guild.id != guild.id:
        return "Target channel must be a text or announcement channel in this server."
    bot_member = guild.me
    if bot_member is not None:
        perms = channel.permissions_for(bot_member)
        if not perms.send_messages or not perms.embed_links:
            return f"Dexel lacks 'Send Messages' or 'Embed Links' permission in #{channel.name}."
    if ping_role is not None:
        if getattr(ping_role, "guild", guild).id != guild.id:
            return "Specified ping role does not exist in this server."
        is_owner = actor is not None and getattr(actor, "id", None) == config.OWNER_ID
        if not is_owner and (actor is None or not hasattr(actor, "guild_permissions") or not can_mention_role(actor, ping_role, channel)):
            return MSG_FEED_PING_DENIED
    return None


async def add_feed_subscription(
    bot: Any,
    db: Any,
    guild: Any,
    actor: Any,
    *,
    channel: Any,
    feed_type: str,
    source_id: str,
    ping_role: Any = None,
    custom_message: Optional[str] = None,
    flair_filter: Optional[str] = None,
    use_webhook: bool = False,
) -> Tuple[bool, str, Optional[int]]:
    """
    Creates a feed for an already resolved source (see resolve_feed_source).
    Checks the channel, Dexel's permissions there, the actor's right to ping ``ping_role``,
    the feed limit and duplicates, then seeds current items so only new ones post.
    Returns (ok, message, feed_id).
    """
    from utils.config_cache import ConfigCacheManager

    problem = check_feed_target(guild, actor, channel, ping_role)
    if problem:
        return False, problem, None
    if db is None:
        return False, "Database unavailable.", None

    max_feeds = FEED_LIMIT
    status, feed_id = await db.create_feed_subscription_checked(
        guild_id=guild.id,
        max_feeds=max_feeds,
        channel_id=channel.id,
        feed_type=feed_type,
        source_id=source_id,
        ping_role_id=ping_role.id if ping_role is not None else None,
        custom_message=custom_message,
        flair_filter=flair_filter,
        use_webhook=bool(use_webhook),
    )
    if status == "quota":
        return False, feed_quota_message(max_feeds), None
    if status == "duplicate":
        return False, MSG_FEED_DUPLICATE, None

    await seed_existing_items(db, feed_id, feed_type, source_id)
    ConfigCacheManager.invalidate_guild(bot, guild.id, "feeds")
    return True, f"Feed added in #{channel.name}.", feed_id


async def remove_feed_subscription(bot: Any, db: Any, guild_id: int, feed_id: int) -> bool:
    """Deletes a feed, only when it belongs to ``guild_id``. Returns True when a row was removed."""
    from utils.config_cache import ConfigCacheManager

    if db is None:
        return False
    deleted = await db.delete_feed_subscription(int(feed_id), guild_id=int(guild_id))
    if deleted:
        ConfigCacheManager.invalidate_guild(bot, int(guild_id), "feeds")
    return bool(deleted)
