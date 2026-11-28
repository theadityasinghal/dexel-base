"""Typed AI failures.

The raw provider text ("All pooled Gemini cascade workers failed...") is for the owner's error log only.
Members see a short card picked by `AIErrorKind` (see `utils/ai_error_ui.py`).
"""

from __future__ import annotations

import asyncio
import enum
from typing import Any, Optional

from utils.llm_pool import (
    extract_error_payload,
    is_auth_error,
    is_daily_quota_exhausted_error,
    is_permanent_model_error,
    is_rate_limit_or_overloaded_error,
)


class AIErrorKind(str, enum.Enum):
    BUSY = "busy"  # 429 / 503 / overloaded / all workers cooling down
    TIMEOUT = "timeout"
    QUOTA = "quota"  # daily quota gone
    BLOCKED = "blocked"  # safety filter or empty answer
    AUTH = "auth"  # bad or revoked key
    BAD_REQUEST = "bad_request"  # model gone, invalid request
    UNKNOWN = "unknown"


class AIUnavailableError(RuntimeError):
    """An AI turn failed. `str(e)` keeps the raw detail for logs; never show it to members."""

    def __init__(
        self,
        message: str,
        *,
        kind: AIErrorKind = AIErrorKind.UNKNOWN,
        status_code: Optional[int] = None,
        retryable: bool = True,
        detail: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable
        self.detail = detail or message


_BLOCKED_MARKERS = ("safety", "blocked", "prohibited", "recitation", "empty parts", "empty or filtered", "no_candidates", "empty response")
_TIMEOUT_MARKERS = ("timed out", "timeout", "deadline")
_BUSY_MARKERS = ("cascade", "503", "high demand", "unavailable", "overloaded", "resource_exhausted", "on cooldown", "429")


def classify(e: Optional[BaseException]) -> AIErrorKind:
    """Map any exception raised while talking to an LLM provider to a member-facing kind."""
    if e is None:
        return AIErrorKind.UNKNOWN
    if isinstance(e, AIUnavailableError):
        return e.kind
    text = str(e).lower()
    try:
        payload = extract_error_payload(e)
    except Exception:
        payload = {}
    code = payload.get("code") or getattr(e, "status_code", getattr(e, "code", None))

    if any(m in text for m in _BLOCKED_MARKERS):
        return AIErrorKind.BLOCKED
    if is_auth_error(e):
        return AIErrorKind.AUTH
    if is_daily_quota_exhausted_error(e):
        return AIErrorKind.QUOTA
    if code == 400 or is_permanent_model_error(e):
        return AIErrorKind.BAD_REQUEST
    if isinstance(e, (TimeoutError, asyncio.TimeoutError)) or code == 504:
        return AIErrorKind.TIMEOUT
    if is_rate_limit_or_overloaded_error(e) or code in (429, 503):
        return AIErrorKind.BUSY
    if any(m in text for m in _TIMEOUT_MARKERS):
        return AIErrorKind.TIMEOUT
    if any(m in text for m in _BUSY_MARKERS):
        return AIErrorKind.BUSY
    return AIErrorKind.UNKNOWN


def wrap(e: BaseException, message: Optional[str] = None) -> AIUnavailableError:
    """Return `e` as an `AIUnavailableError` (unchanged when it already is one)."""
    if isinstance(e, AIUnavailableError):
        return e
    payload: Any
    try:
        payload = extract_error_payload(e)
    except Exception:
        payload = {}
    code = payload.get("code") or getattr(e, "status_code", None)
    kind = classify(e)
    return AIUnavailableError(
        message or str(e),
        kind=kind,
        status_code=code if isinstance(code, int) else None,
        retryable=kind not in (AIErrorKind.AUTH, AIErrorKind.BAD_REQUEST, AIErrorKind.BLOCKED),
    )


def exhausted(message: str, last_error: Any = None) -> AIUnavailableError:
    """Every worker failed. Classify from the last worker error; with none, the pool is just busy or cooling down."""
    if last_error is None:
        return AIUnavailableError(message, kind=AIErrorKind.BUSY)
    cause = last_error if isinstance(last_error, BaseException) else RuntimeError(str(last_error))
    err = wrap(cause, message)
    err.__cause__ = cause
    return err
