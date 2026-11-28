"""
Centralized Content Censoring & Word Filter Engine for Dexel.

Provides fast, regex-based detection and sanitization of severe slurs and hate speech
across user-facing bot components (Music, Starboard, Reminders, Giveaways, etc.).
Maintains an in-memory TTL cache for high-throughput zero-latency checks.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("dexel.censor")

# Persistent in-memory cache: guild_id -> mode ('off', 'censored', 'clean')
# Event-invalidated and pre-warmed on boot; does NOT expire to 'off'.
_censor_cache: Dict[int, str] = {}


# Pre-compiled regex patterns for slurs, hate speech, severe profanity, and vulgarity.
# Word boundaries and negative lookahead/lookbehind prevent false positives
# (e.g. "nigeria", "niger", "vinegar", "classic", "pass", "grass", "asset", "assume", "country", "cocktail").
_EXTENSIVE_CENSOR_PATTERNS = [
    # Severe Slurs & Hate Speech:
    # N-word variations (catching leetspeak: 1, !, |, @, 4, 3, 9, 0, asterisks, and separators)
    r"(?<![a-zA-Z0-9])n+[\W_]*[i1!|l\*]+[\W_]*[g9q6\*]+[\W_]*[g9q6\*]+[\W_]*[a4@e3uohr\*]+[\W_]*[sz]*(?![a-zA-Z0-9])",
    # F-slur variations
    r"(?<![a-zA-Z0-9])f+[\W_]*[a4@\*]+[\W_]*[g9q6\*]+[\W_]*([g9q6\*]+[\W_]*[o0e3i1!|\*]+[\W_]*[t+]+|[g9q6\*]*)[\W_]*[sz]*(?![a-zA-Z0-9])",
    # K-slur
    r"(?<![a-zA-Z0-9])k+[\W_]*[i1!|y\*]+[\W_]*[k9q\*]+[\W_]*[e3\*]*[\W_]*[sz]*(?![a-zA-Z0-9])",
    # C-slur
    r"(?<![a-zA-Z0-9])c+[\W_]*[h]+[\W_]*[i1!|\*]+[\W_]*[n]+[\W_]*[k9q]+[\W_]*[sz]*(?![a-zA-Z0-9])",
    # R-slur
    r"(?<![a-zA-Z0-9])r+[\W_]*[e3\*]+[\W_]*[t+\*]+[\W_]*[a4@\*]+[\W_]*[r\*]+[\W_]*[d]+[a-zA-Z]*(?![a-zA-Z0-9])",
    # Tr-slur
    r"(?<![a-zA-Z0-9])t+[\W_]*[r]+[\W_]*[a4@\*]+[\W_]*[n]+[\W_]*[n]+[\W_]*[y|i1!e3\*]+[\W_]*[sz]*(?![a-zA-Z0-9])",
    # S-slur
    r"(?<![a-zA-Z0-9])s+[\W_]*[p]+[\W_]*[i1!|\*]+[\W_]*[c|k9q]+[\W_]*[sz]*(?![a-zA-Z0-9])",
    # Cripple (derogatory ableist)
    r"(?<![a-zA-Z0-9])c+[\W_]*[r\*]+[\W_]*[i1!|\*]+[\W_]*[p\*]+[\W_]*[p\*]+[\W_]*[l\*]+[\W_]*[e3\*]+(?:s|d)?(?![a-zA-Z0-9])",

    # Profanity, Vulgarity & Explicit Swear Words:
    # Fuck and compounds (f*ck, fuk, motherfucker, fucking, fucked, etc.)
    r"(?<![a-zA-Z0-9])(?:m+o+t+h+e+r+[\W_]*)?f+[\W_]*[u\*0v]+[\W_]*[c\*k]+[\W_]*[k\*]*(?:ing|ed|er|ers|s)?(?![a-zA-Z0-9])",
    # Bitch and derivatives (b*tch, b!tch, bitches, bitching, etc.)
    r"(?<![a-zA-Z0-9])b+[\W_]*[i1!|\*]+[\W_]*[t\*]+[\W_]*[c\*]+[\W_]*[h\*]+(?:es|ing|y|ed)?(?![a-zA-Z0-9])",
    # Shit and compounds (bullshit, shitty, shitting, etc.)
    r"(?<![a-zA-Z0-9])(?:bull|dip|horse)?[\W_]*s+[\W_]*[h\*]+[\W_]*[i1!|\*]+[\W_]*[t\*]+(?:s|ty|ting|ted|head|heads)?(?![a-zA-Z0-9])",
    # Ass and compounds (strict boundaries to avoid pass, class, grass, asset, assume, etc.)
    r"(?<![a-zA-Z0-9])a+[\$s\*]{2,}(?:es)?(?![a-zA-Z0-9])",
    r"(?<![a-zA-Z0-9])(?:dumb|jack|smart|fat|bad|lazy|cheap|tight)[\W_]*a+[\$s\*]{2,}s?(?![a-zA-Z0-9])",
    r"(?<![a-zA-Z0-9])a+[\$s\*]{2,}[\W_]*(?:hole|hat|wipe|clown|face|head|bag|licker)s?(?![a-zA-Z0-9])",
    # Cunt
    r"(?<![a-zA-Z0-9])c+[\W_]*[u\*]+[\W_]*[n\*]+[\W_]*[t\*]+s?(?![a-zA-Z0-9])",
    # Dick and compounds
    r"(?<![a-zA-Z0-9])d+[\W_]*[i1!|\*]+[\W_]*[c\*]*[\W_]*[k\*]+(?:head|heads|bag|bags|s)?(?![a-zA-Z0-9])",
    # Pussy
    r"(?<![a-zA-Z0-9])p+[\W_]*[u\*]+[\W_]*[s\$]+[\W_]*[s\$]+[\W_]*[y\*ie]+s?(?![a-zA-Z0-9])",
    # Cock (excluding cocktail, cockpit, peacock, shuttlecock)
    r"(?<![a-zA-Z0-9])c+[\W_]*[o0\*]+[\W_]*[c\*]*[\W_]*[k\*]+(?:sucker|suckers|head|heads|s)?(?![a-zA-Z0-9]|tail|pit)",
    # Whore
    r"(?<![a-zA-Z0-9])w+[\W_]*[h\*]+[\W_]*[o0\*]+[\W_]*[r\*]+[\W_]*[e3\*]+s?(?![a-zA-Z0-9])",
    # Slut
    r"(?<![a-zA-Z0-9])s+[\W_]*[l\*]+[\W_]*[u\*]+[\W_]*[t\*]+(?:s|ty)?(?![a-zA-Z0-9])",
    # Bastard
    r"(?<![a-zA-Z0-9])b+[\W_]*[a4@\*]+[\W_]*[s\$]+[\W_]*[t\*]+[\W_]*[a4@\*]+[\W_]*[r\*]+[\W_]*[d\*]+s?(?![a-zA-Z0-9])",
    # Piss
    r"(?<![a-zA-Z0-9])p+[\W_]*[i1!|\*]+[\W_]*[s\$]+[\W_]*[s\$]+(?:ed|ing|er|ers|off)?(?![a-zA-Z0-9])",
    # Damn / Goddamn
    r"(?<![a-zA-Z0-9])(?:god)?[\W_]*d+[\W_]*[a4@\*]+[\W_]*[m\*]+[\W_]*[n\*]+(?:ed|it)?(?![a-zA-Z0-9])",
    # Crap
    r"(?<![a-zA-Z0-9])c+[\W_]*[r\*]+[\W_]*[a4@\*]+[\W_]*[p\*]+(?:s|py|ping)?(?![a-zA-Z0-9])",
]

COMPILED_SLUR_REGEX = re.compile("|".join(_EXTENSIVE_CENSOR_PATTERNS), re.IGNORECASE)


def mask_match(m: re.Match[str]) -> str:
    """Masks a detected word, preserving the first letter and replacing the rest with asterisks."""
    word = m.group(0)
    letters = [c for c in word if c.isalnum()]
    if not letters:
        return "****"
    if len(letters) <= 2:
        return "*" * len(letters)
    first_char = letters[0]
    return first_char + "*" * max(3, len(letters) - 1)


def clean_tag_match(m: re.Match[str]) -> str:
    """Replaces a detected word with a clean tag."""
    return "[censored]"


def censor_text(text: Optional[str], mode: str = "off") -> str:
    """
    Sanitizes text according to the specified censor mode.

    Args:
        text: The string to inspect and sanitize.
        mode: Censor mode ('off', 'censored', 'clean').

    Returns:
        Sanitized string (or original string if mode is 'off' or text is None/empty).
    """
    if not text:
        return "" if text is None else text

    clean_mode = str(mode).strip().lower()
    if clean_mode not in ("censored", "clean"):
        return text

    if clean_mode == "clean":
        return COMPILED_SLUR_REGEX.sub(clean_tag_match, text)
    else:  # "censored"
        return COMPILED_SLUR_REGEX.sub(mask_match, text)


def contains_prohibited(text: Optional[str]) -> bool:
    """Checks whether the given text contains any prohibited terms."""
    if not text:
        return False
    return bool(COMPILED_SLUR_REGEX.search(text))


def get_cached_censor_mode(guild_id: Optional[int]) -> str:
    """
    Fast, synchronous in-memory lookup for guild censor mode.
    Returns persistent cached mode ('clean', 'censored') or 'off' by default.
    """
    if not guild_id:
        return "off"
    return _censor_cache.get(guild_id, "off")


# Guilds known to have the censor off (a miss in _censor_cache alone can't tell "off" from "not looked up yet").
_known_off: set = set()


def set_cached_censor_mode(guild_id: int, mode: str) -> None:
    """Updates the in-memory cache for a guild."""
    val = mode.strip().lower() if mode and str(mode).strip().lower() in ("off", "censored", "clean") else "off"
    if val == "off":
        _censor_cache.pop(guild_id, None)
        _known_off.add(guild_id)
    else:
        _censor_cache[guild_id] = val
        _known_off.discard(guild_id)


def invalidate_censor_cache(guild_id: int) -> None:
    """Invalidates the in-memory cache entry for a guild."""
    _censor_cache.pop(guild_id, None)
    _known_off.discard(guild_id)


async def resolve_censor_mode(bot: Any, guild_id: Optional[int]) -> str:
    """
    Asynchronous lookup that checks persistent memory cache and queries database on cache miss.
    Guarantees the in-memory cache is populated before returning.
    """
    if not guild_id:
        return "off"

    if guild_id in _censor_cache:
        return _censor_cache[guild_id]
    if guild_id in _known_off:
        return "off"

    db = getattr(bot, "db_manager", None)
    if not db and getattr(bot, "db_pool", None):
        try:
            from utils.db import DatabaseManager
            db = DatabaseManager(bot.db_pool)
        except Exception:
            pass
    elif not db and hasattr(bot, "get_guild_censor_mode"):
        db = bot

    if db and hasattr(db, "get_guild_censor_mode"):
        try:
            mode = await db.get_guild_censor_mode(guild_id)
            set_cached_censor_mode(guild_id, mode)
            return mode
        except Exception as e:
            logger.debug(f"[Censor] Failed to fetch mode for guild {guild_id}: {e}")

    return "off"


async def warmup_censor_cache(bot: Any) -> int:
    """
    Pre-loads all active guild censor settings from the database into memory.
    Called during bot startup to guarantee zero-latency, restart-proof O(1) checks.
    """
    db = getattr(bot, "db_manager", None)
    if not db and getattr(bot, "db_pool", None):
        try:
            from utils.db import DatabaseManager
            db = DatabaseManager(bot.db_pool)
        except Exception:
            pass
    elif not db and (hasattr(bot, "get_all_guild_censor_settings") or hasattr(bot, "pool")):
        db = bot

    if not db:
        return 0

    try:
        if hasattr(db, "get_all_guild_censor_settings"):
            records = await db.get_all_guild_censor_settings()
        elif hasattr(db, "pool") and db.pool:
            records = await db.pool.fetch(
                "SELECT guild_id, censor_mode AS mode FROM server_profile WHERE censor_mode IN ('censored', 'clean')"
            )
        else:
            return 0

        loaded = 0
        for row in records:
            gid = row.get("guild_id") if isinstance(row, dict) else row["guild_id"]
            mode = row.get("mode") if isinstance(row, dict) else row["mode"]
            if gid and mode in ("censored", "clean"):
                _censor_cache[int(gid)] = str(mode).strip().lower()
                loaded += 1

        logger.info(f"[Censor] Warmed up censor cache: {loaded} active guild(s) loaded into memory.")
        return loaded
    except Exception as e:
        logger.warning(f"[Censor] Error warming up censor cache: {e}")
        return 0
