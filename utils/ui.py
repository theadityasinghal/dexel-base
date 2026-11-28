import asyncio
import re
import unicodedata
from typing import Dict, Tuple, List, Optional, Any, Callable, Union
import logging
import discord
from discord import app_commands
from config import config

logger = logging.getLogger("dexel.ui")

EMOJI_REPLY = "└"
EMOJI_REPLYCONT = "├"
EMOJI_GIFT = "🎁"
EMOJI_OK = "✅"

# Brand Design Tokens
# User Preference: Pure White (0xFFFFFF) for all standard cards, Vibrant Pink (0xEB459E) for Premium
COLOR_DEFAULT = discord.Color(config.COLOR_DEFAULT)
COLOR_PREMIUM = discord.Color(config.COLOR_PREMIUM)

# Curated vibrant, flashy accent colors for giveaways
GIVEAWAY_COLORS: List[int] = [
    0x5865F2,  # Blurple
    0xEB459E,  # Hot Pink
    0x57F287,  # Emerald Green
    0xFEE75C,  # Golden Yellow
    0xED4245,  # Coral Red
    0xE67E22,  # Flame Orange
    0x9B59B6,  # Royal Purple
    0x1ABC9C,  # Cyber Teal
    0x3498DB,  # Sky Blue
    0xE91E63,  # Neon Rose
    0x00D2D3,  # Electric Cyan
    0xF368E0,  # Magenta Lilac
    0xF39C12,  # Warm Amber
    0x2ECC71,  # Vivid Mint
]


def get_random_giveaway_color(seed: Optional[int] = None) -> discord.Color:
    """Returns a vibrant, flashy accent color for giveaways (optionally seeded by giveaway ID)."""
    import random
    if seed is not None:
        val = random.Random(seed).choice(GIVEAWAY_COLORS)
    else:
        val = random.choice(GIVEAWAY_COLORS)
    return discord.Color(val)


def format_tree(title: Optional[str], items: List[str], bold_title: bool = True) -> str:
    """Format a list of strings into a minimal tree hierarchy using reply/replycont."""
    if not items:
        return f"**{title}**" if (title and bold_title) else (title or "")

    lines: List[str] = []
    if title:
        lines.append(f"**{title}**" if bold_title else title)

    for i, item in enumerate(items):
        prefix = EMOJI_REPLY if i == len(items) - 1 else EMOJI_REPLYCONT
        lines.append(f"{prefix} {item}")

    return "\n".join(lines)


def create_card(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Tuple[str, str, bool]]] = None,
    footer: Optional[str] = None,
    footer_icon: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    image_url: Optional[Union[str, List[str]]] = None,
    color: Optional[discord.Color] = None,
    is_premium: bool = False,
    include_divider: bool = False,
) -> discord.Embed:
    """
    Standardized Dexel Card Embed Builder.
    Enforces clean typography, minimalist micro-copy, subtle horizontal dividers (---),
    and strict color discipline (Pure White for standard, Pink for Premium).
    """
    card_color = COLOR_PREMIUM if is_premium else (color or COLOR_DEFAULT)

    # Build description with modern hierarchy
    desc_parts = []
    if subtitle:
        desc_parts.append(subtitle)
    if include_divider and (subtitle or description):
        desc_parts.append("---")
    if description:
        desc_parts.append(description)

    final_description = "\n".join(desc_parts) if desc_parts else None

    embed = discord.Embed(
        title=title,
        description=final_description,
        color=card_color,
    )

    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)
    if image_url:
        img = image_url[0] if isinstance(image_url, (list, tuple)) and image_url else image_url
        if isinstance(img, str):
            embed.set_image(url=img)

    if fields:
        for name, value, inline in fields:
            embed.add_field(name=name, value=value, inline=inline)

    if footer:
        embed.set_footer(text=footer, icon_url=footer_icon)

    return embed


def sanitize_embeds_for_send(
    embeds: Optional[List[discord.Embed]],
    max_total_chars: int = 5500,
    max_embeds: int = 10,
) -> List[discord.Embed]:
    """
    Sanitizes a list of Discord Embed objects before sending, guaranteeing that:
    1. The number of embeds does not exceed max_embeds (Discord limit: 10).
    2. Each embed conforms to Discord field and string limits (<= 25 fields, title <= 256, desc <= 4096, field values <= 1024, etc.).
    3. Aggregate character length across all embeds strictly does not exceed max_total_chars (Discord limit: 6000).
    """
    if not embeds:
        return []

    valid_embeds: List[discord.Embed] = []
    current_total_chars = 0

    for emb in embeds[:max_embeds]:
        if not isinstance(emb, discord.Embed):
            continue

        # Clamp individual string properties
        if emb.title and len(emb.title) > 256:
            emb.title = emb.title[:253] + "..."
        if emb.description and len(emb.description) > 4000:
            emb.description = emb.description[:3950] + "\n• *(truncated)*"
        if emb.footer and emb.footer.text and len(emb.footer.text) > 2000:
            emb.set_footer(text=emb.footer.text[:1997] + "...", icon_url=emb.footer.icon_url)
        if emb.author and emb.author.name and len(emb.author.name) > 256:
            emb.set_author(name=emb.author.name[:253] + "...", url=emb.author.url, icon_url=emb.author.icon_url)

        # Truncate fields if > 25
        if len(emb.fields) > 25:
            trimmed_fields = emb.fields[:24]
            emb.clear_fields()
            for f in trimmed_fields:
                emb.add_field(name=f.name[:250], value=f.value[:1000], inline=f.inline)
            emb.add_field(name="Additional Fields", value=f"{EMOJI_REPLY} *(additional fields truncated)*", inline=False)
        else:
            fields_copy = list(emb.fields)
            emb.clear_fields()
            for f in fields_copy:
                emb.add_field(name=f.name[:250], value=f.value[:1000], inline=f.inline)

        emb_len = len(emb)

        # Check aggregate character budget
        if current_total_chars + emb_len > max_total_chars:
            remaining_budget = max_total_chars - current_total_chars
            if remaining_budget > 300 and len(valid_embeds) == 0:
                # If this is the only embed and it's too large, trim fields / description so it fits
                if emb.fields:
                    emb.clear_fields()
                    emb.description = (emb.description or "")[:remaining_budget - 100] + "\n*(truncated)*"
                else:
                    emb.description = (emb.description or "")[:remaining_budget - 100] + "\n*(truncated)*"
                valid_embeds.append(emb)
            break

        valid_embeds.append(emb)
        current_total_chars += emb_len

    return valid_embeds


def sanitize_view_for_send(view: Optional[discord.ui.View]) -> Optional[discord.ui.View]:
    """
    Sanitizes a Discord UI View before sending, guaranteeing that:
    1. Any Button with a URL has url <= 512 characters and starts with a valid scheme (http://, https://, discord://).
       If an oversized or invalid URL is found, the button is safely removed or neutralized to prevent HTTP 400 (50035).
    2. Button labels do not exceed 80 characters.
    3. Select menus do not exceed 25 options, and placeholder <= 150 characters.
    """
    if view is None or view is discord.utils.MISSING:
        return view

    try:
        def _get_all_items(container):
            items = []
            if hasattr(container, "walk_components"):
                return list(container.walk_components())
            if hasattr(container, "children"):
                for child in list(container.children):
                    items.append(child)
                    if hasattr(child, "children") and isinstance(child.children, (list, tuple)):
                        items.extend(_get_all_items(child))
                    elif hasattr(child, "accessory") and child.accessory:
                        items.append(child.accessory)
            return items

        for item in _get_all_items(view):
            if isinstance(item, discord.ui.Button):
                if getattr(item, "url", None):
                    url_str = str(item.url).strip()
                    if len(url_str) > 512 or not url_str.startswith(("http://", "https://", "discord://")):
                        logger.warning(
                            f"sanitize_view_for_send: Neutralized button with oversized/invalid url ({len(url_str)} chars)"
                        )
                        try:
                            view.remove_item(item)
                        except Exception:
                            item.url = None
                            item.style = discord.ButtonStyle.secondary
                            item.disabled = True
                if item.label and len(item.label) > 80:
                    item.label = item.label[:77] + "..."
            elif isinstance(item, discord.ui.Select):
                if item.placeholder and len(item.placeholder) > 150:
                    item.placeholder = item.placeholder[:147] + "..."
                if len(item.options) > 25:
                    item.options = item.options[:25]
                for opt in item.options:
                    if len(opt.label) > 100:
                        opt.label = opt.label[:97] + "..."
                    if len(opt.value) > 100:
                        opt.value = opt.value[:100]
                    if opt.description and len(opt.description) > 100:
                        opt.description = opt.description[:97] + "..."
    except Exception as e:
        logger.warning(f"Error while sanitizing view: {e}")

    return view


EMOTICON_MAP: Dict[str, str] = {
    ":3": "😺",
    ";3": "😼",
    "<3": "❤️",
    "</3": "💔",
    ":)": "🙂",
    ":-)": "🙂",
    ":(": "🙁",
    ":-(": "🙁",
    ":d": "😃",
    ":-d": "😃",
    ";)": "😉",
    ";-)": "😉",
    ":p": "😛",
    ":-p": "😛",
    ":o": "😮",
    ":-o": "😮",
    "xd": "😆",
    "-_-'": "😑",
    "-_-": "😑",
    ":/": "🫤",
    ":-/": "🫤",
    ":\\": "🫤",
    ":-\\": "🫤",
    ":'(": "😢",
    ":'-(": "😢",
    ":')": "🥹",
    ":'-)": "🥹",
    ">:)": "😈",
    ">:-(": "😠",
    "o_o": "😳",
    "uwu": "🥺",
    "owo": "😳",
    "^w^": "😸",
    "^^": "😊",
    "^_^": "😊",
}

SHORTCODE_MAP: Dict[str, str] = {
    "fire": "🔥",
    "heart": "❤️",
    "pink_heart": "🩷",
    "brown_heart": "🤎",
    "eyes": "👀",
    "sparkles": "✨",
    "sparkle": "✨",
    "thumbsup": "👍",
    "+1": "👍",
    "thumbsdown": "👎",
    "-1": "👎",
    "skull": "💀",
    "100": "💯",
    "tada": "🎉",
    "party": "🎉",
    "salute": "🫡",
    "saluting_face": "🫡",
    "joy": "😂",
    "sob": "😭",
    "thinking": "🤔",
    "smile": "😄",
    "sunglasses": "😎",
    "pray": "🙏",
    "white_check_mark": "✅",
    "check": "✅",
    "x": "❌",
    "star": "⭐",
    "star2": "🌟",
    "rocket": "🚀",
    "cat": "🐱",
    "cat2": "😺",
    "clap": "👏",
    "wave": "👋",
    "ok_hand": "👌",
    "ok": "👌",
    "cool": "😎",
}


def sanitize_discord_reaction(
    emoji: Any,
    guild: Optional[discord.Guild] = None,
) -> Optional[Union[str, discord.Emoji]]:
    """
    Sanitizes and resolves an emoji candidate into a valid Discord reaction emoji.
    - Resolves text emoticons (e.g. ':3' -> '😺', '<3' -> '❤️')
    - Resolves numeric digits to keycaps (e.g. '3' -> '3️⃣')
    - Resolves shortcodes (e.g. ':fire:' / 'fire' -> '🔥')
    - Resolves guild custom emojis by ID or name
    - Preserves valid unicode emojis and custom emoji strings (<:name:id>)
    - Drops invalid plain text to prevent Discord 400 Bad Request (error code 10014: Unknown Emoji)
    """
    if not emoji:
        return None

    if isinstance(emoji, (discord.Emoji, discord.PartialEmoji)):
        return emoji

    if not isinstance(emoji, str):
        emoji = str(emoji)

    raw = emoji.strip()
    if not raw:
        return None

    # 1. Emoticon mapping
    lowered = raw.lower()
    if lowered in EMOTICON_MAP:
        return EMOTICON_MAP[lowered]

    # 2. Single digit / keycap character
    if re.fullmatch(r"[0-9#*]", raw):
        return f"{raw}\uFE0F\u20E3"

    # 3. Shortcode mapping (e.g. :fire: or fire)
    clean_code = raw.strip(":").lower()
    if clean_code in SHORTCODE_MAP:
        return SHORTCODE_MAP[clean_code]

    # 4. Guild custom emoji lookup
    if guild:
        clean_digits = re.sub(r"[^0-9]", "", raw)
        if clean_digits.isdigit() and len(clean_digits) >= 17:
            c_emoji = discord.utils.get(guild.emojis, id=int(clean_digits))
            if c_emoji:
                return c_emoji
        if clean_code:
            c_emoji = discord.utils.get(guild.emojis, name=clean_code)
            if c_emoji:
                return c_emoji

    # 5. Formatted custom emoji <:name:id> or <a:name:id>
    if re.fullmatch(r"<a?:[a-zA-Z0-9_]{2,32}:[0-9]{17,22}>", raw):
        return raw

    # 6. Keycap sequence (e.g. 3️⃣)
    if re.fullmatch(r"[0-9#*]\uFE0F?\u20E3", raw):
        return raw

    # 7. Pure ASCII strings are NOT valid Discord Unicode reactions
    if all(ord(c) < 128 for c in raw):
        return None

    # 8. Check if string contains standard emoji / symbol / pictograph characters
    has_emoji_char = False
    for char in raw:
        code = ord(char)
        cat = unicodedata.category(char)
        if (
            0x1F000 <= code <= 0x1FAFF
            or 0x2600 <= code <= 0x27BF
            or 0x2300 <= code <= 0x23FF
            or 0x2B50 <= code <= 0x2B55
            or cat in ("So", "Sk")
        ):
            has_emoji_char = True
            break

    if has_emoji_char:
        return raw

    return None


def sanitize_discord_reactions(
    emojis: Optional[Union[List[Any], str]],
    guild: Optional[discord.Guild] = None,
    max_emojis: int = 2,
) -> List[Union[str, discord.Emoji]]:
    """
    Sanitizes a list or string of emoji candidates into a list of valid Discord reactions.
    """
    if not emojis:
        return []

    candidates: List[Any] = []
    if isinstance(emojis, (list, tuple)):
        candidates.extend(emojis)
    elif isinstance(emojis, str):
        candidates.extend(emojis.replace(",", " ").split())
    else:
        candidates.append(emojis)

    valid_emojis: List[Union[str, discord.Emoji]] = []
    for c in candidates:
        sanitized = sanitize_discord_reaction(c, guild=guild)
        if sanitized and sanitized not in valid_emojis:
            valid_emojis.append(sanitized)
            if len(valid_emojis) >= max_emojis:
                break

    return valid_emojis


async def send_message_resilient(
    channel: discord.abc.Messageable,
    content: Optional[str] = None,
    embeds: Optional[List[discord.Embed]] = None,
    files: Optional[List[discord.File]] = None,
    view: Optional[discord.ui.View] = None,
    reference: Optional[Union[discord.MessageReference, discord.Message]] = None,
    allowed_mentions: Optional[discord.AllowedMentions] = None,
    context_label: str = "send_message_resilient",
) -> Optional[discord.Message]:
    """
    Sends a message to a Discord channel with progressive fallbacks against:
    - 400 Bad Request (error 50035 / invalid form body, button url > 512, empty message, etc.)
    - 403 Forbidden (error 50013 / missing permissions, e.g. Attach Files or Embed Links)
    - 413 Payload Too Large (file upload too large)
    Guarantees user response text is never silently dropped.
    """
    safe_embeds = sanitize_embeds_for_send(embeds) if embeds else []
    safe_view = sanitize_view_for_send(view) if (view and view is not discord.utils.MISSING) else None

    send_kwargs: Dict[str, Any] = {
        "allowed_mentions": allowed_mentions or discord.AllowedMentions.none(),
    }
    if content:
        send_kwargs["content"] = content
    if safe_embeds:
        send_kwargs["embeds"] = safe_embeds
    if safe_view:
        send_kwargs["view"] = safe_view
    if files:
        send_kwargs["files"] = list(files)
    if reference:
        send_kwargs["reference"] = reference

    # Guard against sending an empty payload
    if not any(k in send_kwargs for k in ("content", "embeds", "files", "view")):
        send_kwargs["content"] = "⚠️ No response content generated."

    # Attempt 1: Full payload
    try:
        return await channel.send(**send_kwargs)
    except (discord.Forbidden, discord.HTTPException) as e:
        is_ref_err = getattr(e, "code", None) == 160002 or "read message history" in str(e).lower() or "cannot reply" in str(e).lower()
        if is_ref_err and "reference" in send_kwargs:
            send_kwargs.pop("reference", None)
            try:
                return await channel.send(**send_kwargs)
            except discord.Forbidden as e2:
                logger.warning(f"Forbidden (403) in {context_label}: {e2}. Initiating permission fallback.")
            except discord.HTTPException as e2:
                logger.warning(f"HTTPException ({e2.status}) in {context_label}: {e2}. Initiating fallback.")
        else:
            if isinstance(e, discord.Forbidden):
                logger.warning(f"Forbidden (403) in {context_label}: {e}. Initiating permission fallback.")
            else:
                logger.warning(f"HTTPException ({e.status}) in {context_label}: {e}. Initiating fallback.")
    except Exception as e:
        logger.error(f"Unexpected error in {context_label} initial send: {e}")
        return None

    # Attempt 2: Drop files (resolves missing 'Attach Files' permission or 413 Payload Too Large)
    if "files" in send_kwargs:
        send_kwargs.pop("files", None)
        # Rewire any attachment:// image in embeds to web URL if available
        if "embeds" in send_kwargs:
            for emb in send_kwargs["embeds"]:
                if emb.image and emb.image.url and emb.image.url.startswith("attachment://"):
                    if emb.url and len(emb.url) <= 2048:
                        emb.set_image(url=emb.url)
                    else:
                        emb.set_image(url=None)

        note = "\n\n*(⚠️ File attachment skipped: missing **Attach Files** permission in this channel or file size limit exceeded.)*"
        cur = send_kwargs.get("content") or ""
        if cur:
            if len(cur) + len(note) <= 2000:
                send_kwargs["content"] = cur + note
        elif not send_kwargs.get("embeds"):
            send_kwargs["content"] = "⚠️ File attachment skipped: missing **Attach Files** permission in this channel."

        try:
            return await channel.send(**send_kwargs)
        except (discord.Forbidden, discord.HTTPException) as e:
            is_ref_err = getattr(e, "code", None) == 160002 or "read message history" in str(e).lower() or "cannot reply" in str(e).lower()
            if is_ref_err and "reference" in send_kwargs:
                send_kwargs.pop("reference", None)
                try:
                    return await channel.send(**send_kwargs)
                except discord.Forbidden as e2:
                    logger.warning(f"Forbidden (403) after dropping files and reference in {context_label}: {e2}")
                except discord.HTTPException as e2:
                    logger.warning(f"HTTPException ({e2.status}) after dropping files and reference in {context_label}: {e2}")
            else:
                if isinstance(e, discord.Forbidden):
                    logger.warning(f"Forbidden (403) after dropping files in {context_label}: {e}")
                else:
                    logger.warning(f"HTTPException ({e.status}) after dropping files in {context_label}: {e}")

    # Attempt 3: Drop view and reference (resolves component form errors / deleted target messages)
    had_view_or_ref = ("view" in send_kwargs or "reference" in send_kwargs)
    send_kwargs.pop("view", None)
    send_kwargs.pop("reference", None)

    if had_view_or_ref:
        if not send_kwargs.get("content") and not send_kwargs.get("embeds"):
            send_kwargs["content"] = "⚠️ Interactive view could not be rendered."
        try:
            return await channel.send(**send_kwargs)
        except discord.Forbidden as e:
            logger.warning(f"Forbidden (403) after dropping view/reference in {context_label}: {e}")
        except discord.HTTPException as e:
            logger.warning(f"HTTPException ({e.status}) after dropping view/reference in {context_label}: {e}")

    # Attempt 4: Drop embeds (resolves missing 'Embed Links' permission or invalid embed payload)
    if "embeds" in send_kwargs:
        send_kwargs.pop("embeds", None)
        cur = send_kwargs.get("content") or ""
        if not cur:
            send_kwargs["content"] = "⚠️ Content could not be rendered due to channel permission limits (Embed Links)."

        try:
            return await channel.send(**send_kwargs)
        except Exception as e:
            logger.error(f"Failed text-only fallback in {context_label}: {e}")

    return None


# =====================================================================
# DISCORD COMPONENTS V2 (LayoutView, Container, Section, Separator)
# =====================================================================

def format_card_header(title: str, threshold: int = 30, fallback: str = "Overview") -> str:
    """
    Formats a card header as H1 bold for short titles (<= threshold chars)
    or H2 bold for long titles (> threshold chars).
    Guarantees a non-empty header string (defaults to fallback) so that
    TextDisplay never receives an invalid empty string.
    """
    clean = str(title or "").strip()
    while clean.startswith("#"):
        clean = clean.lstrip("#").strip()
    if clean.strip("*") == "":
        clean = ""
    if not clean:
        clean = fallback
    if not (clean.startswith("**") and clean.endswith("**")):
        clean = f"**{clean}**"
    level = "#" if len(clean) <= threshold else "##"
    return f"{level} {clean}"


if hasattr(discord.ui, "TextDisplay"):
    _orig_discord_text_display_init = discord.ui.TextDisplay.__init__

    def _safe_text_display_init(self, content: str, *args, **kwargs):
        # Guarantee content is between 1 and 4000 characters to comply with Discord API limits
        raw = str(content if content is not None else "")
        if not raw.strip():
            raw = "\u200b"
        elif len(raw) > 4000:
            raw = raw[:3996] + "..."
        _orig_discord_text_display_init(self, raw, *args, **kwargs)

    discord.ui.TextDisplay.__init__ = _safe_text_display_init


if hasattr(discord.ui, "Container"):
    _orig_discord_container_init = discord.ui.Container.__init__

    def _safe_container_init(self, *children, accent_color=None, **kwargs):
        # Neutralize default white container color so all standard containers are clean and borderless.
        # Hot pink (COLOR_PREMIUM) and custom giveaway accents are preserved.
        if accent_color == COLOR_DEFAULT:
            accent_color = None
        _orig_discord_container_init(self, *children, accent_color=accent_color, **kwargs)

    discord.ui.Container.__init__ = _safe_container_init


class ModernContainer(discord.ui.Container if hasattr(discord.ui, "Container") else object):
    """Native Components V2 Container with borderless standard styling and hot pink premium accent."""
    def __init__(self, *children, is_premium: bool = False, accent_color: Optional[discord.Color] = None, **kwargs):
        color = COLOR_PREMIUM if is_premium else (accent_color if accent_color != COLOR_DEFAULT else None)
        if hasattr(discord.ui, "Container"):
            if color is not None:
                super().__init__(*children, accent_color=color, **kwargs)
            else:
                super().__init__(*children, **kwargs)


def create_v2_card_container(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Any]] = None,
    footer: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    image_url: Optional[Union[str, List[str]]] = None,
    is_premium: bool = False,
    include_divider: bool = True,
    accent_color: Optional[discord.Color] = None,
) -> Optional[Any]:
    """
    Constructs a native Discord Components V2 Container item.
    Uses Container, Section, TextDisplay, Separator, and Thumbnail.
    """
    if not hasattr(discord.ui, "Container"):
        return None

    items = []

    # Title & Subtitle block
    header_lines = []
    if title and str(title).strip():
        header_lines.append(format_card_header(str(title).strip()))
    if subtitle and str(subtitle).strip():
        clean_sub = str(subtitle).strip()
        if not clean_sub.startswith("-#"):
            header_lines.append(f"-# {clean_sub}")
        else:
            header_lines.append(clean_sub)
    
    if header_lines:
        header_text = "\n".join(header_lines)
        if thumbnail_url and hasattr(discord.ui, "Section") and hasattr(discord.ui, "Thumbnail"):
            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(thumbnail_url),
                )
            )
        else:
            items.append(discord.ui.TextDisplay(header_text))

    # For any container having a thumbnail / logo, remove the dash line (Separator)!
    if include_divider and not thumbnail_url and hasattr(discord.ui, "Separator"):
        items.append(discord.ui.Separator(visible=True))

    if description and str(description).strip():
        clean_desc = str(description).strip()
        items.append(discord.ui.TextDisplay(clean_desc[:4000]))

    if fields:
        for f in fields:
            if len(f) >= 2:
                f_name = str(f[0]).strip() or "Field"
                f_val = str(f[1]).strip() or "None"
                field_content = f"**{f_name}**\n{f_val}"
                items.append(discord.ui.TextDisplay(field_content[:4000]))

    if image_url and hasattr(discord.ui, "MediaGallery") and hasattr(discord, "MediaGalleryItem"):
        urls = [image_url] if isinstance(image_url, str) else [u for u in image_url if isinstance(u, str) and u]
        if urls:
            if (fields or description) and include_divider and hasattr(discord.ui, "Separator"):
                items.append(discord.ui.Separator(visible=True))
            gallery_items = [discord.MediaGalleryItem(u) for u in urls[:4]]
            items.append(discord.ui.MediaGallery(*gallery_items))

    if footer and str(footer).strip():
        if include_divider and hasattr(discord.ui, "Separator"):
            items.append(discord.ui.Separator(visible=False))
        clean_footer = str(footer).strip()
        items.append(discord.ui.TextDisplay(f"-# {clean_footer[:3900]}"))

    if not items:
        items.append(discord.ui.TextDisplay("*No content available.*"))

    color = COLOR_PREMIUM if is_premium else (accent_color if accent_color != COLOR_DEFAULT else None)
    if color is not None:
        return discord.ui.Container(*items, accent_color=color)
    return discord.ui.Container(*items)


class ModernV2LayoutView(discord.ui.LayoutView if hasattr(discord.ui, "LayoutView") else discord.ui.View):
    """
    Components V2 Top-Level LayoutView for modern card interfaces.
    Gracefully wraps Container, Section, and ActionRow components.
    Includes centralized error handling, message reference tracking, and graceful timeout cleanup.
    """
    def __init__(self, timeout: Optional[float] = 180.0):
        super().__init__(timeout=timeout)
        self.message: Optional[discord.Message] = None
        # One-shot confirmation shown at the bottom of the card on the next rebuild ("Saved.").
        self.notice: Optional[str] = None

    def take_notice(self) -> Optional[discord.ui.TextDisplay]:
        """Returns the pending notice as a small TextDisplay (and clears it), or None."""
        if not self.notice:
            return None
        text, self.notice = self.notice, None
        return notice_line(text)

    def walk_components(self):
        """Recursively yields all components in this view (including nested children inside Containers and ActionRows)."""
        if hasattr(self, "walk_children"):
            yield from self.walk_children()
            return

        def _walk(items):
            for item in items:
                yield item
                if hasattr(item, "children") and isinstance(item.children, (list, tuple)):
                    yield from _walk(item.children)
                elif hasattr(item, "accessory") and item.accessory:
                    yield item.accessory

        yield from _walk(self.children)

    def disable_all_items(self, include_links: bool = False) -> None:
        """Safely disables all interactive components (buttons, selects, etc.)."""
        for item in self.walk_components():
            if hasattr(item, "disabled"):
                if not include_links and getattr(item, "style", None) == discord.ButtonStyle.link:
                    continue
                item.disabled = True

    async def on_timeout(self) -> None:
        """Safely disable all interactive buttons and selects upon view expiration."""
        try:
            self.disable_all_items()
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        """Centralized UI exception handling and telemetry dispatch."""
        logger = logging.getLogger("dexel.ui")
        logger.warning(f"Unhandled UI exception in {self.__class__.__name__} (item={item}): {error}")

        client = getattr(interaction, "client", None)
        try:
            from utils.error_logger import ErrorLogger
            await ErrorLogger.log_error(
                bot=client,
                error=error,
                interaction=interaction,
                context=f"UI View: {self.__class__.__name__} (item={getattr(item, 'custom_id', item)})",
            )
        except Exception:
            pass

        err_view = create_v2_card_view(
            title="Interaction Error",
            description="An unexpected error occurred while processing this action. Please try again.",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


class ModernModal(discord.ui.Modal):
    """
    Standardized base modal that provides unified error reporting and graceful user fallbacks.
    Intercepts unhandled on_submit exceptions, formats submitted field values, dispatches
    diagnostic telemetry to ErrorLogger, and responds with a clean ephemeral error card.
    """

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        """Centralized modal exception handling and telemetry dispatch."""
        logger = logging.getLogger("dexel.ui.modal")
        logger.warning(f"Unhandled modal exception in {self.__class__.__name__} ('{getattr(self, 'title', 'Modal')}'): {error}")

        client = getattr(interaction, "client", None)
        try:
            from utils.error_logger import ErrorLogger
            await ErrorLogger.log_modal_error(
                bot=client,
                interaction=interaction,
                modal=self,
                error=error,
            )
        except Exception:
            pass

        err_view = create_v2_card_view(
            title="Form Error",
            description="An unexpected error occurred while processing this form. Please try again.",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass


def setup_modal_error_handling() -> None:
    """
    Globally patches default discord.ui.Modal.on_error so that ANY modal that does not
    override on_error will automatically report rich telemetry to ErrorLogger and provide
    a clean ephemeral failure card to the user instead of hanging or failing silently.
    """
    async def global_modal_on_error(self: discord.ui.Modal, interaction: discord.Interaction, error: Exception) -> None:
        logger = logging.getLogger("dexel.ui.modal")
        logger.warning(f"Unhandled modal exception in {self.__class__.__name__} ('{getattr(self, 'title', 'Modal')}'): {error}")

        client = getattr(interaction, "client", None)
        try:
            from utils.error_logger import ErrorLogger
            await ErrorLogger.log_modal_error(
                bot=client,
                interaction=interaction,
                modal=self,
                error=error,
            )
        except Exception:
            pass

        err_view = create_v2_card_view(
            title="Form Error",
            description="An unexpected error occurred while processing this form. Please try again.",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=err_view, ephemeral=True)
            else:
                await interaction.followup.send(view=err_view, ephemeral=True)
        except Exception:
            pass

    discord.ui.Modal.on_error = global_modal_on_error


def create_v2_card_view(
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    description: Optional[str] = None,
    fields: Optional[List[Any]] = None,
    footer: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    image_url: Optional[Union[str, List[str]]] = None,
    is_premium: bool = False,
    include_divider: bool = True,
    accent_color: Optional[discord.Color] = None,
    items: Optional[List[Any]] = None,
    timeout: Optional[float] = None,
) -> discord.ui.LayoutView:
    """
    Creates a complete Components V2 LayoutView containing a stylized card container.
    """
    view = ModernV2LayoutView(timeout=timeout)
    container = create_v2_card_container(
        title=title,
        subtitle=subtitle,
        description=description,
        fields=fields,
        footer=footer,
        thumbnail_url=thumbnail_url,
        image_url=image_url,
        is_premium=is_premium,
        include_divider=include_divider,
        accent_color=accent_color,
    )
    if container:
        if items:
            for item in items:
                container.add_item(item)
        view.add_item(container)
    return view


create_card_view = create_v2_card_view


class Secrecy:
    """Helper to check owner and main guild IDs."""

    def __init__(self):
        self.owner_id = config.OWNER_ID
        self.main_guild_id = config.MAIN_GUILD_ID

    def usercheck(self, member: discord.User | discord.Member) -> bool:
        return member.id == self.owner_id

    def guildcheck(self, guild: discord.Guild) -> bool:
        return guild.id == self.main_guild_id


class MenuSelect(discord.ui.Select):
    """Generic select menu for displaying paginated/categorized views."""

    def __init__(self, pages: Dict[str, Tuple[str, str]], placeholder: str = "Choose an option..."):
        self.pages = pages
        options = [discord.SelectOption(label=label, value=key) for key, (label, _) in pages.items()]
        super().__init__(placeholder=placeholder, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        label, desc = self.pages[self.values[0]]
        view = create_v2_card_view(title=label, description=desc)
        # Re-attach select menu to new view
        row = discord.ui.ActionRow()
        row.add_item(MenuSelect(self.pages, placeholder=self.placeholder))
        view.children[0].add_item(row)
        await interaction.response.edit_message(view=view)


class MenuView(ModernV2LayoutView):
    """Components V2 LayoutView container for MenuSelect restricted to the command author."""

    def __init__(self, pages: Dict[str, Tuple[str, str]], author_id: int, timeout: float = 120.0):
        super().__init__(timeout=timeout)
        self.pages = pages
        self.author_id = author_id
        self._build_layout()

    def _build_layout(self, current_key: Optional[str] = None) -> None:
        self.clear_items()
        first_key = current_key or list(self.pages.keys())[0]
        label, desc = self.pages[first_key]
        container = create_v2_card_container(title=label, description=desc)
        row = discord.ui.ActionRow()
        row.add_item(MenuSelect(self.pages))
        container.add_item(row)
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This menu is not for you.", ephemeral=True)
            return False
        return True


class ServerInstallationPromptView(ModernV2LayoutView):
    """Components V2 Interactive view providing direct link buttons to add Dexel and join support."""

    def __init__(self, title: Optional[str] = None, description: Optional[str] = None) -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container()
        header = format_card_header(title or "🚀 Add Dexel to Your Server")
        desc = description or "-# Choose an option below to get started:"
        container.add_item(discord.ui.TextDisplay(f"{header}\n{desc}"))
        row = discord.ui.ActionRow()
        if config.INVITE_URL:
            row.add_item(discord.ui.Button(label="Add to Server", style=discord.ButtonStyle.link, url=config.INVITE_URL))
        if config.GUILD_INVITE_LINK:
            row.add_item(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
        if len(row.children) > 0:
            container.add_item(row)
        self.add_item(container)


class PaginatorView(ModernV2LayoutView):
    """Modern Components V2 interactive paginator with navigation controls."""

    def __init__(
        self,
        pages: List[Any],
        author_id: int,
        timeout: float = 120.0,
        title: Optional[str] = None,
        footer_prefix: str = "Page",
    ) -> None:
        super().__init__(timeout=timeout)
        self.pages = pages
        self.author_id = author_id
        self.current_page = 0
        self.title = title
        self.footer_prefix = footer_prefix
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        page_data = self.pages[self.current_page] if self.pages else ""
        if isinstance(page_data, str):
            if self.title:
                container.add_item(discord.ui.TextDisplay(format_card_header(self.title)))
                container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay(page_data))
        elif isinstance(page_data, dict):
            p_title = page_data.get("title", self.title)
            if p_title:
                container.add_item(discord.ui.TextDisplay(format_card_header(p_title)))
                container.add_item(discord.ui.Separator(visible=True))
            if page_data.get("description"):
                container.add_item(discord.ui.TextDisplay(page_data["description"]))
            if page_data.get("fields"):
                for f_name, f_val in page_data["fields"]:
                    container.add_item(discord.ui.TextDisplay(f"**{f_name}**\n{f_val}"))
        elif isinstance(page_data, discord.Embed):
            if page_data.title:
                container.add_item(discord.ui.TextDisplay(format_card_header(page_data.title)))
                container.add_item(discord.ui.Separator(visible=True))
            if page_data.description:
                container.add_item(discord.ui.TextDisplay(page_data.description))
            if page_data.fields:
                for f in page_data.fields:
                    container.add_item(discord.ui.TextDisplay(f"**{f.name}**\n{f.value}"))

        container.add_item(discord.ui.Separator(visible=True))
        
        # Navigation row inside container
        nav_row = discord.ui.ActionRow()
        prev_btn = discord.ui.Button(
            emoji=_icon("prev"),
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page == 0),
            custom_id="paginator_prev",
        )
        prev_btn.callback = self._on_prev
        nav_row.add_item(prev_btn)

        page_count_btn = discord.ui.Button(
            label=f"{self.current_page + 1} / {max(len(self.pages), 1)}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            custom_id="paginator_count",
        )
        nav_row.add_item(page_count_btn)

        next_btn = discord.ui.Button(
            emoji=_icon("forward"),
            style=discord.ButtonStyle.secondary,
            disabled=(self.current_page >= len(self.pages) - 1),
            custom_id="paginator_next",
        )
        next_btn.callback = self._on_next
        nav_row.add_item(next_btn)

        container.add_item(nav_row)
        self.add_item(container)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.current_page > 0:
            self.current_page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.current_page < len(self.pages) - 1:
            self.current_page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This interactive menu is not for you.", ephemeral=True)
            return False
        return True


class ConfirmationView(ModernV2LayoutView):
    """Components V2 Standard confirmation / cancellation view."""

    def __init__(
        self,
        author_id: int,
        prompt_text: str = "Are you sure you want to proceed?",
        timeout: float = 300.0,
        confirm_label: str = "Confirm",
        title: str = "Are you sure?",
    ) -> None:
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.prompt_text = prompt_text
        self.confirm_label = confirm_label
        self.title = title
        self.value: Optional[bool] = None
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay(f"{format_card_header(self.title)}\n{self.prompt_text}"))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        confirm_btn = discord.ui.Button(label=self.confirm_label[:80], emoji=_icon("check"), style=discord.ButtonStyle.danger, custom_id="confirm_action")
        confirm_btn.callback = self._on_confirm
        row.add_item(confirm_btn)

        cancel_btn = discord.ui.Button(label="Cancel", emoji=_icon("close"), style=discord.ButtonStyle.secondary, custom_id="cancel_action")
        cancel_btn.callback = self._on_cancel
        row.add_item(cancel_btn)

        container.add_item(row)
        self.add_item(container)

    async def _on_confirm(self, interaction: discord.Interaction) -> None:
        self.value = True
        self.stop()
        await interaction.response.defer()

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        self.value = False
        self.stop()
        await interaction.response.defer()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot confirm or cancel this action.", ephemeral=True)
            return False
        return True


# =====================================================================
# DASHBOARD BUILDING BLOCKS
# =====================================================================
# Button-style rule for control panels:
#   * one primary (blurple) button per card: its main next action;
#   * the master on/off button is success ("Turn on") while the module is off, secondary while on;
#   * feature toggles are secondary and show state with a check / x icon and "Name: On|Off";
#   * danger only for destructive actions (delete, reset), which go through confirm_in_place();
#   * every button carries a minimal icon (utils.icons.icon); sub-pages get back_button(),
#     setup panels have no close button and send an ephemeral result after a change (utils/modules/panel.py).
# The music booth's playback toggles are exempt.

def _icon(name: str):
    from utils.icons import icon
    return icon(name)


def module_header(
    title: str,
    module: Optional[str] = None,
    status: Optional[str] = None,
    subtitle: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
):
    """Card header: title, one plain status sentence, optional subtitle, module thumbnail on the right.

    `module` picks the stylized thumbnail from utils.icons.THUMBS; pass thumbnail_url to override
    (e.g. track artwork). Returns a Section (or a TextDisplay when no thumbnail is available).
    """
    lines = [format_card_header(title)]
    if status:
        lines.append(str(status).strip()[:900])
    if subtitle:
        sub = str(subtitle).strip()
        lines.append(sub if sub.startswith("-#") else f"-# {sub}")
    text = discord.ui.TextDisplay("\n".join(lines)[:4000])
    url = thumbnail_url
    if url is None and module:
        from utils.icons import THUMBS
        url = THUMBS.get(module)
    if url:
        return discord.ui.Section(text, accessory=discord.ui.Thumbnail(url))
    return text


def status_line(enabled: bool, on_text: str, off_text: str) -> str:
    """'**Starboard is on.** Posts ...' style first line for module_header()."""
    return on_text if enabled else off_text


def notice_line(text: str) -> discord.ui.TextDisplay:
    """Small in-place confirmation line, e.g. '✓ Saved.'"""
    from utils.icons import text_icon
    return discord.ui.TextDisplay(f"-# {text_icon('check')} {str(text).strip()[:300]}")


def empty_hint(text: str) -> str:
    """Consistent empty-state line: what's missing and what to press."""
    return f"-# {str(text).strip()}"


def icon_button(
    label: Optional[str] = None,
    icon_name: Optional[str] = None,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    callback: Optional[Callable] = None,
    disabled: bool = False,
    custom_id: Optional[str] = None,
    url: Optional[str] = None,
    theme: Any = None,
) -> discord.ui.Button:
    """A button with a minimal icon (in `theme`'s set when given, see utils/theme.py); callback wired by
    assignment like every dashboard."""
    kwargs: Dict[str, Any] = {"style": discord.ButtonStyle.link if url else style, "disabled": disabled}
    if label:
        kwargs["label"] = str(label)[:80]
    if icon_name:
        if theme is not None:
            from utils.theme import icon as _theme_icon

            kwargs["emoji"] = _theme_icon(theme, icon_name)
        else:
            kwargs["emoji"] = _icon(icon_name)
    if url:
        kwargs["url"] = url
    elif custom_id:
        kwargs["custom_id"] = custom_id
    btn = discord.ui.Button(**kwargs)
    if callback is not None and not url:
        btn.callback = callback
    return btn


def toggle_button(name: str, on: bool, callback: Callable, disabled: bool = False) -> discord.ui.Button:
    """Feature toggle: secondary, state shown by icon and label ('Self-Star: On')."""
    return icon_button(f"{name}: {'On' if on else 'Off'}", "check" if on else "close",
                       discord.ButtonStyle.secondary, callback, disabled=disabled)


def master_toggle_button(enabled: bool, callback: Callable, on_label: str = "Turn on",
                         off_label: str = "Turn off", disabled: bool = False) -> discord.ui.Button:
    """Module on/off: green "Turn on" while off, red "Turn off" while on."""
    if enabled:
        return icon_button(off_label, "power", discord.ButtonStyle.danger, callback, disabled=disabled)
    return icon_button(on_label, "power", discord.ButtonStyle.success, callback, disabled=disabled)


def back_button(callback: Callable, label: str = "Back") -> discord.ui.Button:
    return icon_button(label, "return", discord.ButtonStyle.secondary, callback)


async def _close_message(interaction: discord.Interaction) -> None:
    try:
        await interaction.response.defer()
        await interaction.delete_original_response()
        return
    except discord.HTTPException:
        pass
    try:
        if interaction.message:
            await interaction.message.delete()
    except discord.HTTPException:
        pass


def close_button(label: Optional[str] = None) -> discord.ui.Button:
    """Dismisses the panel (deletes the message, ephemeral or not)."""
    return icon_button(label, "close", discord.ButtonStyle.secondary, _close_message)


async def confirm_in_place(
    interaction: discord.Interaction,
    prompt: str,
    confirm_label: str = "Confirm",
    title: str = "Are you sure?",
    timeout: float = 300.0,
) -> bool:
    """Swaps the current panel for a confirm card in the same message and waits for an answer.

    The caller then re-renders its panel with `interaction.edit_original_response(view=...)`
    (the original component interaction stays valid for 15 minutes).
    """
    view = ConfirmationView(interaction.user.id, prompt, timeout=timeout,
                            confirm_label=confirm_label, title=title)
    if interaction.response.is_done():
        await interaction.edit_original_response(view=view)
    else:
        await interaction.response.edit_message(view=view)
    await view.wait()
    return view.value is True


def nav_row(*buttons: discord.ui.Item) -> discord.ui.ActionRow:
    """ActionRow from up to 5 items, skipping None."""
    row = discord.ui.ActionRow()
    for b in buttons:
        if b is not None:
            row.add_item(b)
    return row


class SetupStep:
    """One page of a SetupWizardView.

    body(wizard) -> str: the explanation shown under the step title.
    build(wizard) -> list of items (ActionRows / selects wrapped in rows) for this step, or None.
    ready(wizard) -> bool: whether Next is enabled (default: always). skippable: shows Skip instead
    of a disabled Next while not ready (so a skippable step needs a `ready` function, otherwise
    it is always ready and shows Next).
    """

    def __init__(self, title: str, body: Callable[["SetupWizardView"], str],
                 build: Optional[Callable[["SetupWizardView"], List[Any]]] = None,
                 ready: Optional[Callable[["SetupWizardView"], bool]] = None, skippable: bool = False):
        self.title = title
        self.body = body
        self.build = build
        self.ready = ready
        self.skippable = skippable


class SetupWizardView(ModernV2LayoutView):
    """Short first-time setup flow: Step N of M, Back / Next / Skip, and a final "Turn on".

    Step components store choices in `wizard.state` (and may save straight away), then call
    `await wizard.refresh(interaction, notice=...)`. `on_finish(interaction, wizard)` runs from the
    final button and is responsible for enabling the module and showing the dashboard.
    """

    def __init__(self, author_id: int, module: str, title: str, steps: List[SetupStep],
                 on_finish: Callable, finish_label: str = "Turn on", timeout: float = 600.0):
        # `module` is both the thumbnail key and the commandGate module (they match for every wizard).
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.module = module
        # Read by install_component_gate: this view lives in utils/, so it can't be resolved by package.
        self.gate_module = module
        self.title = title
        self.steps = steps
        self.on_finish = on_finish
        self.finish_label = finish_label
        self.index = 0
        self.state: Dict[str, Any] = {}
        self.build()

    @property
    def step(self) -> SetupStep:
        return self.steps[self.index]

    def build(self) -> None:
        self.clear_items()
        step = self.step
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(module_header(
            self.title, self.module, f"**Step {self.index + 1} of {len(self.steps)}: {step.title}**"))
        container.add_item(discord.ui.TextDisplay(step.body(self)[:3500]))
        if step.build:
            for item in step.build(self) or []:
                container.add_item(item)
        notice = self.take_notice()
        if notice:
            container.add_item(notice)
        container.add_item(discord.ui.Separator(visible=True))

        ready = step.ready(self) if step.ready else True
        last = self.index == len(self.steps) - 1
        buttons: List[discord.ui.Button] = []
        if self.index > 0:
            buttons.append(back_button(self._back))
        if last:
            buttons.append(icon_button(self.finish_label, "power", discord.ButtonStyle.success,
                                       self._finish, disabled=not ready))
        elif ready or not step.skippable:
            buttons.append(icon_button("Next", "forward", discord.ButtonStyle.primary, self._next,
                                       disabled=not ready))
        else:
            buttons.append(icon_button("Skip", "forward", discord.ButtonStyle.secondary, self._next))
        buttons.append(close_button())
        container.add_item(nav_row(*buttons))
        self.add_item(container)

    async def refresh(self, interaction: discord.Interaction, notice: Optional[str] = None) -> None:
        self.notice = notice
        self.build()
        if interaction.response.is_done():
            await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)

    async def _back(self, interaction: discord.Interaction) -> None:
        self.index = max(0, self.index - 1)
        await self.refresh(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        self.index = min(len(self.steps) - 1, self.index + 1)
        await self.refresh(interaction)

    async def _finish(self, interaction: discord.Interaction) -> None:
        self.stop()
        await self.on_finish(interaction, self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This setup is not for you.", ephemeral=True)
            return False
        return True
