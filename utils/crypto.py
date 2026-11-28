import base64
import hashlib
import logging
import os
import re
from typing import Optional
from cryptography.fernet import Fernet
from config import config

logger = logging.getLogger("dexel.crypto")

# Precompiled regex patterns for sensitive tokens and credentials
_SECRET_PATTERNS = [
    # Discord Bot Tokens
    (re.compile(r"(?:mfa\.[a-z0-9_-]{20,}|[a-z0-9_-]{23,28}\.[a-z0-9_-]{6,7}\.[a-z0-9_-]{27,})", re.IGNORECASE), "[REDACTED_DISCORD_TOKEN]"),
    # PostgreSQL / DB connection URIs with passwords
    (re.compile(r"(postgres(?:ql)?:\/\/[^:]+:)([^@\s]+)(@[^\s]+)", re.IGNORECASE), r"\1[REDACTED_PASSWORD]\3"),
    # Bearer tokens
    (re.compile(r"(Bearer\s+)[a-zA-Z0-9_\-\.]{20,}", re.IGNORECASE), r"\1[REDACTED_BEARER_TOKEN]"),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"), "[REDACTED_GOOGLE_API_KEY]"),
    # OpenAI, Groq, NVIDIA, Anthropic API keys
    (re.compile(r"\b(sk-[a-zA-Z0-9_\-]{20,}|sk-ant-[a-zA-Z0-9_\-]{20,}|gsk_[a-zA-Z0-9_\-]{20,}|nvapi-[a-zA-Z0-9_\-]{20,})\b"), "[REDACTED_API_KEY]"),
]

_SENSITIVE_PARAM_NAMES = {"api_key", "token", "secret", "password", "auth", "key", "authorization"}


def is_sensitive_key_name(name: str) -> bool:
    """Checks whether an option, parameter, or modal field name implies confidential data."""
    if not name:
        return False
    lower = name.lower()
    return any(term in lower for term in _SENSITIVE_PARAM_NAMES)


def mask_secret_value(value: str, reveal_chars: int = 4) -> str:
    """Masks a secret string, optionally revealing the last few characters."""
    if not value:
        return ""
    val_str = str(value).strip()
    if len(val_str) <= reveal_chars:
        return "•" * len(val_str)
    return ("•" * (len(val_str) - reveal_chars)) + val_str[-reveal_chars:]


def scrub_sensitive_data(text: str) -> str:
    """Redacts known tokens, passwords, connection strings, and API keys from arbitrary text."""
    if not text or not isinstance(text, str):
        return text
    scrubbed = text
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


class EncryptionKeyMissing(RuntimeError):
    """ENCRYPTION_KEY is not set, so members' own API keys can't be stored or read."""


def byok_enabled() -> bool:
    """Own API keys (BYOK) work only when ENCRYPTION_KEY is set."""
    return bool((os.getenv("ENCRYPTION_KEY") or "").strip())


def _get_fernet_key() -> bytes:
    """A 32-byte url-safe base64 Fernet key derived from ENCRYPTION_KEY.

    There is deliberately no fallback secret: a key derived from a public constant (this repo is open source)
    or from the bot token would let anyone with database access decrypt every stored API key."""
    raw_secret = (os.getenv("ENCRYPTION_KEY") or "").strip()
    if not raw_secret:
        raise EncryptionKeyMissing("ENCRYPTION_KEY is not set; own API keys are disabled.")
    digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_api_key(plain_key: str) -> str:
    """Encrypts an API key string. Raises EncryptionKeyMissing when ENCRYPTION_KEY is not set."""
    if not plain_key or not plain_key.strip():
        return ""
    fernet = Fernet(_get_fernet_key())
    encrypted_bytes = fernet.encrypt(plain_key.strip().encode("utf-8"))
    return encrypted_bytes.decode("utf-8")


def decrypt_api_key(ciphertext: str) -> Optional[str]:
    """Decrypts a ciphertext string back into the plaintext API key."""
    if not ciphertext or not ciphertext.strip():
        return None
    try:
        fernet = Fernet(_get_fernet_key())
        decrypted_bytes = fernet.decrypt(ciphertext.strip().encode("utf-8"))
        return decrypted_bytes.decode("utf-8")
    except Exception:
        return None

