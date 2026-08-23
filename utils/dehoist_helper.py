import re
import unicodedata
from typing import Optional, Tuple, List, Dict, Any, Set
import discord


# Standard symbols, math symbols, invisible/zero-width unicode, zalgo, and emojis commonly used for hoisting
# ASCII symbols and punctuation: ! " # $ % & ' ( ) * + , - . / : ; < = > ? @ [ \ ] ^ _ ` { | } ~
ASCII_HOIST_CHARS = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

# Unicode ranges for zero-width, invisible, formatting, and mathematical symbols
INVISIBLE_UNICODE_CHARS = {
    "\u200b",  # Zero-width space
    "\u200c",  # Zero-width non-joiner
    "\u200d",  # Zero-width joiner
    "\u200e",  # Left-to-right mark
    "\u200f",  # Right-to-left mark
    "\u202a",  # Left-to-right embedding
    "\u202b",  # Right-to-left embedding
    "\u202c",  # Pop directional formatting
    "\u202d",  # Left-to-right override
    "\u202e",  # Right-to-left override
    "\u202f",  # Narrow no-break space
    "\u2060",  # Word joiner
    "\u2061",  # Function application
    "\u2062",  # Invisible times
    "\u2063",  # Invisible separator
    "\u2064",  # Invisible plus
    "\ufeff",  # Zero width no-break space / Byte Order Mark
    "\u180e",  # Mongolian vowel separator
    "\u17b5",  # Khmer vowel inherent aq
    "\u034f",  # Combining grapheme joiner
    "\u00a0",  # Non-breaking space
    "\u3000",  # Ideographic space
    "\u2800",  # Braille blank
}

# Regex matching leading hoist characters, symbols, whitespace, invisible chars, and non-alphanumeric punctuation
LEADING_HOIST_REGEX = re.compile(
    r"^[\s!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~\u2000-\u200f\u2028-\u202f\u205f\u2060-\u206f\u3000\ufeff\u180e\u17b5\u034f\u00a0\u2800\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65]+"
)


def get_hoist_char(name: str, custom_chars: str = "") -> Optional[str]:
    """
    Returns the first hoisting character if name starts with one, otherwise None.
    """
    if not name:
        return None

    first_char = name[0]

    # Check custom characters if provided
    if custom_chars and first_char in custom_chars:
        return first_char

    # Check ASCII symbols
    if first_char in ASCII_HOIST_CHARS:
        return first_char

    # Check invisible unicode characters
    if first_char in INVISIBLE_UNICODE_CHARS:
        return first_char

    # Check unicode category: Punctuation (P*), Symbol (S*), Mark (M*), Other/Control/Format (C*)
    category = unicodedata.category(first_char)
    if category.startswith(("P", "S", "M", "C", "Z")):
        return first_char

    # Check regex match
    match = LEADING_HOIST_REGEX.match(name)
    if match:
        return match.group(0)[0]

    return None


def is_hoisted(name: str, custom_chars: str = "") -> bool:
    """
    Check if a display name or username starts with a hoist character or invisible character.
    """
    return get_hoist_char(name, custom_chars) is not None


def cleanse_name(
    name: str,
    strategy: str = "strip",
    fallback_template: str = "Dehoisted {username}",
    custom_chars: str = "",
    username: str = "",
) -> str:
    """
    Cleanses a hoisted name according to strategy ('strip' or 'replace') and formats fallback.
    Ensures result is non-empty and clamped to Discord's 32-character nickname limit.
    """
    effective_username = username or name or "User"

    # Strategy 1: Replace entirely with fallback template
    if strategy.lower() == "replace":
        cleaned = fallback_template.replace("{username}", effective_username).replace("{clean}", effective_username)
        cleaned = cleaned.strip()
        if not cleaned:
            cleaned = f"Dehoisted {effective_username}"
        return cleaned[:32]

    # Strategy 2: Strip leading hoist characters
    cleaned = name
    if custom_chars:
        # Strip custom chars first
        escaped_custom = re.escape(custom_chars)
        cleaned = re.sub(rf"^[{escaped_custom}]+", "", cleaned)

    # Strip standard leading hoist characters
    cleaned = LEADING_HOIST_REGEX.sub("", cleaned)
    cleaned = cleaned.strip()

    # If the remaining characters are still starting with invisible/unicode symbols or empty
    while cleaned and is_hoisted(cleaned, custom_chars):
        cleaned = cleaned[1:].strip()

    # Check if cleansed string has at least 1 valid alphanumeric / letter character
    has_letters_or_digits = any(c.isalnum() for c in cleaned)

    if not cleaned or not has_letters_or_digits or len(cleaned) < 1:
        # Name was made up entirely of hoist chars; fallback to formatted template
        cleaned = fallback_template.replace("{username}", effective_username).replace("{clean}", effective_username)
        cleaned = cleaned.strip()
        if not cleaned:
            cleaned = f"Dehoisted {effective_username}"

    # Ensure max 32 chars (Discord nickname limit)
    return cleaned[:32]


def check_member_dehoistable(
    member: discord.Member,
    bot_member: discord.Member,
    config: Dict[str, Any],
    moderator: Optional[discord.Member] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Evaluates whether a member is currently hoisted and whether the bot/moderator has permission to dehoist them.
    
    Returns:
        (is_hoisted: bool, cleansed_name: Optional[str], skip_reason: Optional[str])
    """
    name_to_check = member.nick or member.name
    custom_chars = config.get("custom_hoist_chars", "")
    strategy = config.get("action_mode", "strip")
    fallback = config.get("fallback_name", "Dehoisted {username}")
    ignore_bots = config.get("ignore_bots", True)
    exempt_roles = config.get("exempt_roles", [])

    if not is_hoisted(name_to_check, custom_chars):
        return False, None, None

    # Member is hoisted! Let's check permissions & hierarchy
    if member.id == member.guild.owner_id:
        return True, None, "Member is the Server Owner."

    if member.bot and ignore_bots:
        return True, None, "Bot accounts are ignored by server configuration."

    if member.id == bot_member.id:
        return True, None, "Cannot dehoist Dexel bot itself."

    # Check Bot Role Hierarchy
    if member.top_role >= bot_member.top_role:
        return True, None, f"Member's highest role ({member.top_role.name}) is higher than or equal to Dexel's role."

    # Check Moderator Role Hierarchy (if manual moderation)
    if moderator and moderator.id != member.guild.owner_id:
        if member.top_role >= moderator.top_role:
            return True, None, f"Member's highest role ({member.top_role.name}) is higher than or equal to your top role."

    # Check Exempt Roles
    if exempt_roles:
        member_role_ids = {r.id for r in member.roles}
        for exempt_id in exempt_roles:
            try:
                if int(exempt_id) in member_role_ids:
                    return True, None, f"Member has an exempt role (<@&{exempt_id}>)."
            except (ValueError, TypeError):
                continue

    # Member is eligible for dehoisting!
    cleansed = cleanse_name(
        name=name_to_check,
        strategy=strategy,
        fallback_template=fallback,
        custom_chars=custom_chars,
        username=member.name,
    )

    return True, cleansed, None
