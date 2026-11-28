"""Button and text icons.

Every icon has a unicode emoji (``FALLBACK``), so panels work with any bot token and need no
uploaded app emojis. ``icon(name)`` is for buttons, ``text_icon(name)`` for icons inside text.
"""

from __future__ import annotations

from typing import Dict, Union

import discord

FALLBACK: Dict[str, str] = {
    # music
    "autoplay": "♾️", "back": "⏮️", "play": "▶️", "pause": "⏸️", "next": "⏭️", "loop": "🔁", "loop1": "🔂", "listplus": "➕",
    "love": "❤️", "volume": "🔊", "volup": "➕", "voldown": "➖", "effects": "🎛️",
    "queue": "📃", "lyrics": "🎤", "info": "ℹ️", "headphones": "🎧", "music": "🎵", "shuffle": "🔀",
    # general controls
    "settings": "⚙️", "power": "🔌", "channel": "#️⃣", "role": "🛡️", "clock": "🕒", "list": "📋",
    "plus": "➕", "minus": "➖", "trash": "🗑️", "edit": "✏️", "bell": "🔔", "megaphone": "📣",
    "ban": "🚫", "boost": "📈", "return": "⬅️", "close": "✖️", "refresh": "🔄", "check": "✅",
    "search": "🔍", "send": "📤", "eye": "👀", "users": "👥", "user": "👤", "hand": "👋", "door": "🚪", "link": "🔗",
    "star": "⭐", "ticket": "🎫", "gift": "🎁", "sparkles": "✨", "test": "🧪", "reset": "↩️",
    "prev": "◀️", "forward": "▶️", "message": "💬", "image": "🖼️", "palette": "🎨", "pin": "📌",
    "mail": "✉️", "bot": "🤖", "gauge": "🔢", "home": "🏠", "folder": "🗂️", "key": "🔑",
    "lock": "🔒", "stop": "⏹️", "globe": "🌐", "rules": "📜", "help": "❔", "wand": "🪄",
    "chart": "📊", "trophy": "🏆", "calendar": "📅", "up": "⬆️", "down": "⬇️",
    # agent chat
    "brain": "🧠", "hammer": "🔨", "file": "📄", "undo": "↩️", "calculator": "🧮", "fail": "❌",
    "loader": "⏳", "alert": "⚠️", "database": "🗄️",
    # words used by module themes
    "crown": "👑", "coin": "🪙", "dice": "🎲", "split": "🤝", "steal": "🦹", "server": "🖥️", "ai": "✨",
}

# Shown on "working" lines while an action runs.
LOADING = "⏳"

# Module thumbnails for panel headers. Empty: headers render without a picture.
THUMBS: Dict[str, str] = {}


def icon(name: str) -> Union[discord.Emoji, str]:
    """The emoji for a button icon."""
    return FALLBACK.get(name, "▫️")


def text_icon(name: str) -> Union[discord.Emoji, str]:
    """The emoji for an icon placed inside message text."""
    return FALLBACK.get(name, "▫️")


def custom_emoji(name: str, fallback: Union[discord.Emoji, str] = "") -> Union[discord.Emoji, str]:
    """Themed emoji lookup kept for module code; Dexel Base ships no custom emojis, so this is the fallback."""
    return fallback


def thumb(module: str) -> str:
    """A module's header thumbnail URL, or an empty string when there is none."""
    return THUMBS.get(module, "")
