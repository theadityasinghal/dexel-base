"""Module looks ("themes"): the icons and fallbacks one module uses, in one object.

Dexel Base ships one neutral look: every theme uses the shared unicode icons (utils/icons.py) and plain
white cards. A theme still maps words to icons (``emoji(theme, "prize")`` -> the gift icon), so module code
can ask for an icon by meaning. Forks can add emoji prefixes and accents here to give a module its own look.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

import discord

from utils.icons import LOADING, custom_emoji, icon as _base_icon, text_icon as _base_text_icon


@dataclass(frozen=True)
class Theme:
    key: str
    text_prefix: str = ""            # emojis inside text (``y_check``)
    button_prefix: str = ""          # emojis on buttons (``yb_check``)
    anim_prefix: str = ""            # animated emojis (``ya_live``)
    custom_prefix: str = ""          # owner uploads that win over everything (``tny_gold``)
    branch: Tuple[str, str] = ("", "")   # (last, middle) tree branch emoji names
    accent: Optional[int] = None     # container accent; None = Dexel's borderless white
    palette: Mapping[str, Tuple[int, int, int]] = field(default_factory=dict)
    fallback_words: Mapping[str, str] = field(default_factory=dict)   # word -> icon name for `emoji`
    grey_alias: Mapping[str, str] = field(default_factory=dict)       # icon names with no grey copy -> one that has
    animated: FrozenSet[str] = frozenset()                            # words with an animated emoji
    fail_icon: str = "close"         # icon on a failed result message
    loading_name: str = ""           # animated emoji used as the working spinner

    @property
    def plain(self) -> bool:
        return not (self.text_prefix or self.button_prefix)


DEFAULT = Theme(key="dexel")


# Giveaways.
GIVEAWAY = Theme(
    key="gaw",
    fallback_words={
        "giveaway": "gift", "prize": "gift", "winner": "crown", "entries": "coin", "members": "users",
        "odds": "chart", "time": "clock", "upcoming": "calendar", "host": "user", "done": "check",
        "alert": "alert", "closed": "lock", "required": "key", "blocked": "ban", "bonus": "star",
        "rules": "rules", "reroll": "dice", "split": "split", "steal": "steal", "loading": "coin",
    },
    fail_icon="alert",
)

# Greetings.
GREETINGS = Theme(
    key="grt",
    fallback_words={
        "wave": "hand", "welcome": "hand", "goodbye": "door", "door": "door", "lamp": "sparkles", "mug": "love",
        "rain": "message", "loading": "loader", "theme": "palette", "dm": "mail", "picture": "image",
        "channel": "channel", "role": "role", "done": "check", "alert": "alert",
    },
    fail_icon="alert",
)

# Tickets. The card accent follows the ticket's state (TICKET_ACCENT).
TICKETS = Theme(
    key="tkt",
    fallback_words={
        "ticket": "ticket", "topic": "list", "staff": "role", "claim": "hand", "release": "undo", "waiting": "clock",
        "serving": "hand", "called": "bell", "bell": "bell", "closed": "lock", "transcript": "file", "ai": "sparkles",
        "loading": "loader", "done": "check", "alert": "alert", "member": "user", "flip": "ticket", "lamp": "clock",
    },
    fail_icon="alert",
)

# Ticket states -> container accent.
TICKET_ACCENT = {"waiting": 0xFF5A36, "ai": 0xFF5A36, "called": 0xF0B232, "serving": 0x23A55A, "closed": 0x4E5058}

THEMES: Dict[str, Theme] = {}  # filled after the last theme below


THEMES.update({t.key: t for t in (DEFAULT, GIVEAWAY, GREETINGS, TICKETS)})


def custom_prefixes() -> Tuple[str, ...]:
    return tuple(t.custom_prefix for t in THEMES.values() if t.custom_prefix)


# --- emojis --------------------------------------------------------------------------------------

def icon(theme: Optional[Theme], name: str) -> Any:
    """Button icon in this theme."""
    base = _base_icon(name)
    if theme is None or not theme.button_prefix:
        return base
    return custom_emoji(f"{theme.button_prefix}{name}", base)


def text_icon(theme: Optional[Theme], name: str) -> Any:
    """Icon inside text in this theme."""
    base = _base_text_icon(name)
    if theme is None or not theme.text_prefix:
        return base
    return custom_emoji(f"{theme.text_prefix}{name}", base)


def branch(theme: Optional[Theme], last: bool) -> Any:
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT

    base = EMOJI_REPLY if last else EMOJI_REPLYCONT
    if theme is None or not theme.branch[0]:
        return base
    return custom_emoji(theme.branch[0] if last else theme.branch[1], base)


def emoji(theme: Theme, word: str, animated: bool = False) -> Any:
    """A themed emoji for text by meaning. In order: the owner's `<custom_prefix><word>` upload, the animated one
    (when asked for and there is one), the themed icon, then the grey icon."""
    base = theme.fallback_words.get(word, word)
    grey = theme.grey_alias.get(base, base)
    fallback = custom_emoji(f"{theme.text_prefix}{base}", text_icon(theme, grey)) if theme.text_prefix else text_icon(theme, grey)
    moving = word if word in theme.animated else base if base in theme.animated else None
    if animated and moving and theme.anim_prefix:
        fallback = custom_emoji(f"{theme.anim_prefix}{moving}", fallback)
    return custom_emoji(f"{theme.custom_prefix}{word}", fallback) if theme.custom_prefix else fallback


def loading(theme: Optional[Theme]) -> Any:
    if theme is None or not theme.loading_name:
        return LOADING
    return custom_emoji(theme.loading_name, LOADING)


# --- views ---------------------------------------------------------------------------------------

_DX_EMOJI = re.compile(r"<(a?):dx_(t_)?([a-z0-9]+)_[0-9a-f]{6}:\d+>")
_DX_NAME = re.compile(r"dx_([a-z0-9]+)_[0-9a-f]{6}")
_CONFIRM_IDS = {"confirm_action": "check", "cancel_action": "close"}


def themeize(view: discord.ui.LayoutView, theme: Optional[Theme]) -> discord.ui.LayoutView:
    """Swap Dexel's shared white/grey icons and branches for the theme's on a view built by shared code.

    Idempotent: themed emojis are uploaded as ``dx_<prefix>_<name>_<hash>``, which the patterns can't match
    (the extra underscore). Unicode fallbacks are left alone."""
    if theme is None or theme.plain:
        return view
    from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT

    for item in view.walk_children():
        if isinstance(item, discord.ui.Button):
            if item.custom_id in _CONFIRM_IDS:
                item.emoji = icon(theme, _CONFIRM_IDS[item.custom_id])
            elif item.emoji is not None:
                match = _DX_NAME.fullmatch(getattr(item.emoji, "name", "") or "")
                if match:
                    item.emoji = icon(theme, match.group(1))
        elif isinstance(item, discord.ui.TextDisplay):
            text = item.content.replace(EMOJI_REPLYCONT, str(branch(theme, False))).replace(EMOJI_REPLY, str(branch(theme, True)))
            item.content = _DX_EMOJI.sub(lambda m: str(text_icon(theme, m.group(3))), text)
    return view


def tree(lines: Sequence[str], theme: Optional[Theme] = None) -> str:
    """Lines joined with reply-tree branches (the last one gets the closing branch)."""
    return "\n".join(f"{branch(theme, i == len(lines) - 1)} {line}" for i, line in enumerate(lines))


def settings_grid(rows: Any, theme: Optional[Theme] = None) -> List[discord.ui.Item]:
    """'**Label**' then the value on a branch, optional button on the right."""
    items: List[discord.ui.Item] = []
    for label, value, button in rows:
        text = discord.ui.TextDisplay(f"**{label}**\n{branch(theme, True)} {value}"[:1000])
        items.append(discord.ui.Section(text, accessory=button) if button is not None else text)
    return items


def result_view(text: str, ok: bool = True, theme: Optional[Theme] = None) -> discord.ui.LayoutView:
    from utils.ui import COLOR_DEFAULT

    fail = (theme or DEFAULT).fail_icon
    view = discord.ui.LayoutView()
    view.add_item(discord.ui.Container(
        discord.ui.TextDisplay(f"{text_icon(theme, 'check' if ok else fail)} {str(text).strip()[:1900]}"),
        accent_color=COLOR_DEFAULT if ok else discord.Color.red(),
    ))
    return view


async def send_result(interaction: discord.Interaction, text: str, ok: bool = True,
                      theme: Optional[Theme] = None) -> None:
    """Separate ephemeral message describing what just happened (or why it didn't)."""
    view = result_view(text, ok, theme)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)
    except discord.HTTPException:
        pass
