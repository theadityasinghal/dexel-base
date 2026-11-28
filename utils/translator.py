from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
import aiohttp
import discord
from discord import app_commands

logger = logging.getLogger("dexel.translator")

# Comprehensive ISO-639-1 Language Dictionary (Code -> Display Name)
LANGUAGES: Dict[str, str] = {
    "auto": "Auto-Detect",
    "af": "Afrikaans",
    "sq": "Albanian",
    "am": "Amharic",
    "ar": "Arabic",
    "hy": "Armenian",
    "az": "Azerbaijani",
    "eu": "Basque",
    "be": "Belarusian",
    "bn": "Bengali",
    "bs": "Bosnian",
    "bg": "Bulgarian",
    "ca": "Catalan",
    "ceb": "Cebuano",
    "ny": "Chichewa",
    "zh-cn": "Chinese (Simplified)",
    "zh-tw": "Chinese (Traditional)",
    "zh": "Chinese",
    "co": "Corsican",
    "hr": "Croatian",
    "cs": "Czech",
    "da": "Danish",
    "nl": "Dutch",
    "en": "English",
    "eo": "Esperanto",
    "et": "Estonian",
    "tl": "Filipino",
    "fi": "Finnish",
    "fr": "French",
    "fy": "Frisian",
    "gl": "Galician",
    "ka": "Georgian",
    "de": "German",
    "el": "Greek",
    "gu": "Gujarati",
    "ht": "Haitian Creole",
    "ha": "Hausa",
    "haw": "Hawaiian",
    "he": "Hebrew",
    "iw": "Hebrew",
    "hi": "Hindi",
    "hmn": "Hmong",
    "hu": "Hungarian",
    "is": "Icelandic",
    "ig": "Igbo",
    "id": "Indonesian",
    "ga": "Irish",
    "it": "Italian",
    "ja": "Japanese",
    "jw": "Javanese",
    "kn": "Kannada",
    "kk": "Kazakh",
    "km": "Khmer",
    "rw": "Kinyarwanda",
    "ko": "Korean",
    "ku": "Kurdish (Kurmanji)",
    "ky": "Kyrgyz",
    "lo": "Lao",
    "la": "Latin",
    "lv": "Latvian",
    "lt": "Lithuanian",
    "lb": "Luxembourgish",
    "mk": "Macedonian",
    "mg": "Malagasy",
    "ms": "Malay",
    "ml": "Malayalam",
    "mt": "Maltese",
    "mi": "Maori",
    "mr": "Marathi",
    "mn": "Mongolian",
    "my": "Myanmar (Burmese)",
    "ne": "Nepali",
    "no": "Norwegian",
    "or": "Odia (Oriya)",
    "ps": "Pashto",
    "fa": "Persian",
    "pl": "Polish",
    "pt": "Portuguese",
    "pa": "Punjabi",
    "ro": "Romanian",
    "ru": "Russian",
    "sm": "Samoan",
    "gd": "Scots Gaelic",
    "sr": "Serbian",
    "st": "Sesotho",
    "sn": "Shona",
    "sd": "Sindhi",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "so": "Somali",
    "es": "Spanish",
    "su": "Sundanese",
    "sw": "Swahili",
    "sv": "Swedish",
    "tg": "Tajik",
    "ta": "Tamil",
    "tt": "Tatar",
    "te": "Telugu",
    "th": "Thai",
    "tr": "Turkish",
    "tk": "Turkmen",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "ug": "Uyghur",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "cy": "Welsh",
    "xh": "Xhosa",
    "yi": "Yiddish",
    "yo": "Yoruba",
    "zu": "Zulu",
}

# Inverted lookup (lowercase name -> code)
LANGUAGE_LOOKUP: Dict[str, str] = {
    name.lower(): code for code, name in LANGUAGES.items()
}


@dataclass
class TranslationResult:
    """Dataclass holding structured translation results."""
    translated_text: str
    original_text: str
    source_lang_code: str
    target_lang_code: str
    source_lang_name: str
    target_lang_name: str
    success: bool
    error: Optional[str] = None


def resolve_language_code(query: Optional[str], default: str = "en") -> str:
    """
    Resolves a user-provided language string (e.g. 'Spanish', 'es', 'Español') into an ISO code.
    """
    if not query or not query.strip():
        return default

    clean = query.strip().lower()
    if clean in LANGUAGES:
        return clean

    if clean in LANGUAGE_LOOKUP:
        return LANGUAGE_LOOKUP[clean]

    # Prefix / substring match on names
    for name_lower, code in LANGUAGE_LOOKUP.items():
        if clean in name_lower or name_lower.startswith(clean):
            return code

    return clean if len(clean) <= 5 else default


def get_language_name(code: str) -> str:
    """Returns the human-readable display name for a language code."""
    norm = code.lower().strip()
    return LANGUAGES.get(norm, norm.upper())


# Top 25 Choices for Slash Command "to" (Target Language)
LANGUAGE_CHOICES_TO: List[app_commands.Choice[str]] = [
    app_commands.Choice(name="English (en)", value="en"),
    app_commands.Choice(name="Spanish (es)", value="es"),
    app_commands.Choice(name="French (fr)", value="fr"),
    app_commands.Choice(name="German (de)", value="de"),
    app_commands.Choice(name="Japanese (ja)", value="ja"),
    app_commands.Choice(name="Chinese Simplified (zh-cn)", value="zh-cn"),
    app_commands.Choice(name="Hindi (hi)", value="hi"),
    app_commands.Choice(name="Korean (ko)", value="ko"),
    app_commands.Choice(name="Russian (ru)", value="ru"),
    app_commands.Choice(name="Portuguese (pt)", value="pt"),
    app_commands.Choice(name="Italian (it)", value="it"),
    app_commands.Choice(name="Arabic (ar)", value="ar"),
    app_commands.Choice(name="Dutch (nl)", value="nl"),
    app_commands.Choice(name="Turkish (tr)", value="tr"),
    app_commands.Choice(name="Vietnamese (vi)", value="vi"),
    app_commands.Choice(name="Indonesian (id)", value="id"),
    app_commands.Choice(name="Thai (th)", value="th"),
    app_commands.Choice(name="Polish (pl)", value="pl"),
    app_commands.Choice(name="Swedish (sv)", value="sv"),
    app_commands.Choice(name="Greek (el)", value="el"),
    app_commands.Choice(name="Hebrew (he)", value="he"),
    app_commands.Choice(name="Bengali (bn)", value="bn"),
    app_commands.Choice(name="Ukrainian (uk)", value="uk"),
    app_commands.Choice(name="Filipino (tl)", value="tl"),
    app_commands.Choice(name="Czech (cs)", value="cs"),
]

# Top 25 Choices for Slash Command "from" (Source Language)
LANGUAGE_CHOICES_FROM: List[app_commands.Choice[str]] = [
    app_commands.Choice(name="Auto-Detect (auto)", value="auto"),
    app_commands.Choice(name="English (en)", value="en"),
    app_commands.Choice(name="Spanish (es)", value="es"),
    app_commands.Choice(name="French (fr)", value="fr"),
    app_commands.Choice(name="German (de)", value="de"),
    app_commands.Choice(name="Japanese (ja)", value="ja"),
    app_commands.Choice(name="Chinese Simplified (zh-cn)", value="zh-cn"),
    app_commands.Choice(name="Hindi (hi)", value="hi"),
    app_commands.Choice(name="Korean (ko)", value="ko"),
    app_commands.Choice(name="Russian (ru)", value="ru"),
    app_commands.Choice(name="Portuguese (pt)", value="pt"),
    app_commands.Choice(name="Italian (it)", value="it"),
    app_commands.Choice(name="Arabic (ar)", value="ar"),
    app_commands.Choice(name="Dutch (nl)", value="nl"),
    app_commands.Choice(name="Turkish (tr)", value="tr"),
    app_commands.Choice(name="Vietnamese (vi)", value="vi"),
    app_commands.Choice(name="Indonesian (id)", value="id"),
    app_commands.Choice(name="Thai (th)", value="th"),
    app_commands.Choice(name="Polish (pl)", value="pl"),
    app_commands.Choice(name="Swedish (sv)", value="sv"),
    app_commands.Choice(name="Greek (el)", value="el"),
    app_commands.Choice(name="Hebrew (he)", value="he"),
    app_commands.Choice(name="Bengali (bn)", value="bn"),
    app_commands.Choice(name="Ukrainian (uk)", value="uk"),
    app_commands.Choice(name="Filipino (tl)", value="tl"),
]


async def language_autocomplete(
    interaction: Any,
    current: str,
) -> List[app_commands.Choice[str]]:
    """Autocomplete generator for Discord slash command language parameters."""
    query = current.lower().strip()
    choices: List[app_commands.Choice[str]] = []

    # Priority popular languages
    popular_codes = [
        "en", "es", "fr", "de", "ja", "zh-cn", "hi", "ko", "ru", "pt",
        "it", "ar", "nl", "tr", "vi", "id", "th", "pl", "sv", "el", "he"
    ]

    if not query:
        for code in popular_codes[:25]:
            choices.append(app_commands.Choice(name=f"{LANGUAGES[code]} ({code})", value=code))
        return choices

    # Filter matching languages
    for code, name in LANGUAGES.items():
        if query in code.lower() or query in name.lower():
            label = f"{name} ({code})" if code != "auto" else "Auto-Detect (auto)"
            choices.append(app_commands.Choice(name=label[:100], value=code))
            if len(choices) >= 25:
                break

    return choices


class GoogleTranslator:
    """
    Asynchronous, free Google Translate client with high-reliability dual endpoint fallback.
    """

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    }

    @classmethod
    async def translate(
        cls,
        text: str,
        target_lang: str = "en",
        source_lang: str = "auto",
        timeout: float = 10.0,
    ) -> TranslationResult:
        """
        Translates text from source_lang to target_lang using Free Google Translate API.
        """
        clean_text = text.strip()
        if not clean_text:
            return TranslationResult(
                translated_text="",
                original_text=text,
                source_lang_code=source_lang,
                target_lang_code=target_lang,
                source_lang_name=get_language_name(source_lang),
                target_lang_name=get_language_name(target_lang),
                success=False,
                error="Text is empty.",
            )

        sl = resolve_language_code(source_lang, default="auto")
        tl = resolve_language_code(target_lang, default="en")

        # Attempt 1: clients5.google.com JSON endpoint
        try:
            url = "https://clients5.google.com/translate_a/t"
            params = {
                "client": "dict-chrome-ex",
                "sl": sl,
                "tl": tl,
                "q": clean_text,
            }
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(headers=cls.HEADERS, timeout=client_timeout) as session:
                async with session.get(url, params=params) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        detected_code = sl
                        translated = ""

                        if isinstance(data, list) and len(data) > 0:
                            first = data[0]
                            if isinstance(first, list) and len(first) > 0:
                                translated = str(first[0])
                                if len(first) > 1 and first[1]:
                                    detected_code = str(first[1])
                            elif isinstance(first, str):
                                translated = first

                        if translated:
                            final_src = detected_code if sl == "auto" else sl
                            return TranslationResult(
                                translated_text=html.unescape(translated),
                                original_text=clean_text,
                                source_lang_code=final_src,
                                target_lang_code=tl,
                                source_lang_name=get_language_name(final_src),
                                target_lang_name=get_language_name(tl),
                                success=True,
                            )
        except Exception as e:
            logger.debug(f"clients5 translation attempt failed: {e}")

        # Attempt 2: translate.google.com/m HTML fallback endpoint
        try:
            fallback_url = "https://translate.google.com/m"
            params = {
                "sl": sl,
                "tl": tl,
                "q": clean_text,
            }
            client_timeout = aiohttp.ClientTimeout(total=timeout)
            async with aiohttp.ClientSession(headers=cls.HEADERS, timeout=client_timeout) as session:
                async with session.get(fallback_url, params=params) as resp:
                    if resp.status == 200:
                        html_text = await resp.text()
                        match = re.search(r'<div[^>]*class=\"result-container\"[^>]*>(.*?)</div>', html_text, re.DOTALL)
                        if match:
                            raw_result = match.group(1).strip()
                            clean_result = html.unescape(raw_result)
                            return TranslationResult(
                                translated_text=clean_result,
                                original_text=clean_text,
                                source_lang_code=sl,
                                target_lang_code=tl,
                                source_lang_name=get_language_name(sl),
                                target_lang_name=get_language_name(tl),
                                success=True,
                            )
        except Exception as e:
            logger.warning(f"Google translate HTML fallback failed: {e}")

        return TranslationResult(
            translated_text="",
            original_text=clean_text,
            source_lang_code=sl,
            target_lang_code=tl,
            source_lang_name=get_language_name(sl),
            target_lang_name=get_language_name(tl),
            success=False,
            error="Translation service temporarily unavailable. Please try again shortly.",
        )


def extract_message_text(message: Any) -> str:
    """
    Extracts all readable human text from a Discord message or message snapshot.
    Supports standard content, embeds (author, title, description, fields, footer),
    Components V2 (Containers, TextDisplays, SectionComponents, LabelComponents, Buttons, Select menus),
    polls, and forwarded message snapshots.
    """
    if not message:
        return ""

    parts: List[str] = []

    # 1. Standard text content
    content = getattr(message, "content", "")
    if content and str(content).strip():
        parts.append(str(content).strip())

    # 2. Classic & Rich Embeds
    embeds = getattr(message, "embeds", []) or []
    for embed in embeds:
        embed_parts: List[str] = []
        author = getattr(embed, "author", None)
        if author and getattr(author, "name", None):
            embed_parts.append(f"[{author.name}]")
        if getattr(embed, "title", None):
            embed_parts.append(f"**{embed.title}**")
        if getattr(embed, "description", None):
            embed_parts.append(str(embed.description))
        for field in getattr(embed, "fields", []) or []:
            f_name = getattr(field, "name", "").strip()
            f_val = getattr(field, "value", "").strip()
            if f_name and f_val:
                embed_parts.append(f"**{f_name}**\n{f_val}")
            elif f_name or f_val:
                embed_parts.append(f_name or f_val)
        footer = getattr(embed, "footer", None)
        if footer and getattr(footer, "text", None):
            embed_parts.append(f"-# {footer.text}")
        if embed_parts:
            parts.append("\n".join(embed_parts))

    # 3. Components V2 & Legacy Components
    def extract_from_components(components: Any) -> List[str]:
        c_lines: List[str] = []
        for c in components:
            # TextDisplay (has .content)
            if hasattr(c, "content") and c.content:
                c_lines.append(str(c.content).strip())
            # LabelComponent / Button (has .label)
            if hasattr(c, "label") and c.label:
                c_lines.append(str(c.label).strip())
            # LabelComponent (has .description)
            if hasattr(c, "description") and c.description:
                c_lines.append(str(c.description).strip())
            # SelectMenu (has .placeholder)
            if hasattr(c, "placeholder") and c.placeholder:
                c_lines.append(str(c.placeholder).strip())
            # SelectMenu options
            if hasattr(c, "options") and c.options:
                for opt in c.options:
                    lbl = getattr(opt, "label", "")
                    desc = getattr(opt, "description", "")
                    if lbl:
                        c_lines.append(str(lbl).strip())
                    if desc:
                        c_lines.append(str(desc).strip())
            # Recursive traversal for Container, ActionRow, SectionComponent
            if hasattr(c, "children") and c.children:
                c_lines.extend(extract_from_components(c.children))
            if hasattr(c, "accessory") and c.accessory:
                c_lines.extend(extract_from_components([c.accessory]))
            if hasattr(c, "component") and c.component:
                c_lines.extend(extract_from_components([c.component]))
        return c_lines

    components = getattr(message, "components", []) or []
    comp_lines = extract_from_components(components)
    if comp_lines:
        parts.append("\n".join(comp_lines))

    # 4. Polls
    poll = getattr(message, "poll", None)
    if poll:
        poll_parts: List[str] = []
        question = getattr(poll, "question", None)
        q_text = getattr(question, "text", str(question)) if question else ""
        if q_text:
            poll_parts.append(f"[Poll] {q_text}")
        answers = getattr(poll, "answers", []) or []
        for ans in answers:
            ans_text = getattr(ans, "text", "") or getattr(getattr(ans, "media", None), "text", "")
            if ans_text:
                poll_parts.append(f"• {ans_text}")
        if poll_parts:
            parts.append("\n".join(poll_parts))

    # 5. Snapshots (Forwarded Messages)
    snapshots = getattr(message, "message_snapshots", []) or []
    for snap in snapshots:
        snap_text = extract_message_text(snap)
        if snap_text:
            parts.append(f"[Forwarded Message]\n{snap_text}")

    return "\n\n".join(p for p in parts if p.strip()).strip()

