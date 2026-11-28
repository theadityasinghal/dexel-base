import re
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Tuple
import zoneinfo


# Curated list of common timezones for autocomplete
COMMON_TIMEZONES = [
    "UTC",
    "Asia/Kolkata",
    "Asia/Tokyo",
    "Asia/Shanghai",
    "Asia/Dubai",
    "Asia/Singapore",
    "Asia/Seoul",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "America/Sao_Paulo",
    "Europe/London",
    "Europe/Paris",
    "Europe/Berlin",
    "Europe/Rome",
    "Europe/Madrid",
    "Europe/Amsterdam",
    "Europe/Moscow",
    "Australia/Sydney",
    "Australia/Melbourne",
    "Pacific/Auckland",
    "Pacific/Honolulu",
    "Africa/Cairo",
    "Africa/Johannesburg",
]


def validate_timezone(tz_name: str) -> bool:
    """Check if the timezone name is valid in zoneinfo."""
    try:
        zoneinfo.ZoneInfo(tz_name.strip())
        return True
    except Exception:
        return False


def get_user_zone(tz_name: Optional[str]) -> zoneinfo.ZoneInfo:
    """Return ZoneInfo object for the given tz_name, falling back to UTC."""
    if tz_name:
        try:
            return zoneinfo.ZoneInfo(tz_name.strip())
        except Exception:
            pass
    return zoneinfo.ZoneInfo("UTC")


def _parse_relative_time(duration_str: str) -> Optional[timedelta]:
    """Parse relative time string like '10m', '2h', '1d', '1w', '1h30m', '45s'."""
    clean_str = duration_str.strip()
    if not clean_str:
        return None

    # Handle standard units: w (weeks), d (days), h (hours), m (minutes), s (seconds)
    pattern = re.compile(
        r"^(?:(\d+)\s*w(?:eeks?)?)?\s*(?:(\d+)\s*d(?:ays?)?)?\s*(?:(\d+)\s*h(?:ours?|rs?)?)?\s*(?:(\d+)\s*m(?:inutes?|ins?)?)?\s*(?:(\d+)\s*s(?:econds?|secs?)?)?$",
        re.IGNORECASE,
    )
    match = pattern.match(clean_str)
    if not match or not any(match.groups()):
        return None

    weeks, days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    total_seconds = weeks * 604800 + days * 86400 + hours * 3600 + minutes * 60 + seconds
    if total_seconds <= 0:
        return None

    return timedelta(seconds=total_seconds)


def parse_absolute_time(time_str: str, tz_name: str = "UTC") -> Optional[datetime]:
    """
    Parse an absolute time string into a timezone-aware UTC datetime.
    Supports formats:
    - '15:30', '3:30pm', '09:00' (schedules today or tomorrow depending on whether time has passed)
    - 'tomorrow 15:30', 'tomorrow 3pm'
    - 'YYYY-MM-DD HH:MM', 'YYYY-MM-DD HH:MM:SS'
    - 'DD-MM-YYYY HH:MM'
    """
    clean = time_str.strip().lower()
    user_tz = get_user_zone(tz_name)
    now_local = datetime.now(user_tz)

    is_tomorrow = False
    if clean.startswith("tomorrow "):
        is_tomorrow = True
        clean = clean[len("tomorrow ") :].strip()
    elif clean.startswith("tomorrow"):
        is_tomorrow = True
        clean = clean[len("tomorrow") :].strip()

    # 1. Check for time only: e.g. 15:30, 3:30pm, 3pm, 09:00
    time_12h_match = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", clean)
    if time_12h_match:
        hr = int(time_12h_match.group(1))
        mn = int(time_12h_match.group(2) or 0)
        meridiem = time_12h_match.group(3)
        if meridiem == "pm" and hr < 12:
            hr += 12
        elif meridiem == "am" and hr == 12:
            hr = 0
        if 0 <= hr <= 23 and 0 <= mn <= 59:
            target_date = now_local.date() + timedelta(days=1 if is_tomorrow else 0)
            target_local = now_local.replace(
                year=target_date.year,
                month=target_date.month,
                day=target_date.day,
                hour=hr,
                minute=mn,
                second=0,
                microsecond=0,
            )
            # If not explicitly tomorrow and the time has already passed today, schedule for tomorrow
            if not is_tomorrow and target_local <= now_local:
                target_local += timedelta(days=1)
            return target_local.astimezone(timezone.utc)

    # 2. Check 24-hour time only: e.g. 15:30, 09:00, 15:30:00
    time_24h_match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", clean)
    if time_24h_match:
        hr = int(time_24h_match.group(1))
        mn = int(time_24h_match.group(2))
        sec = int(time_24h_match.group(3) or 0)
        if 0 <= hr <= 23 and 0 <= mn <= 59 and 0 <= sec <= 59:
            target_date = now_local.date() + timedelta(days=1 if is_tomorrow else 0)
            target_local = now_local.replace(
                year=target_date.year,
                month=target_date.month,
                day=target_date.day,
                hour=hr,
                minute=mn,
                second=sec,
                microsecond=0,
            )
            if not is_tomorrow and target_local <= now_local:
                target_local += timedelta(days=1)
            return target_local.astimezone(timezone.utc)

    # 3. Check full date + time formats
    date_formats = [
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%d/%m/%Y %H:%M",
    ]
    for fmt in date_formats:
        try:
            parsed = datetime.strptime(clean, fmt)
            target_local = parsed.replace(tzinfo=user_tz)
            target_utc = target_local.astimezone(timezone.utc)
            if target_utc > datetime.now(timezone.utc):
                return target_utc
        except ValueError:
            continue

    return None


def _parse_time_input(input_str: str, tz_name: str = "UTC") -> Optional[datetime]:
    """
    Parse any user time input, trying relative parsing first then absolute parsing.
    Returns timezone-aware UTC datetime.
    """
    rel = _parse_relative_time(input_str)
    if rel:
        return datetime.now(timezone.utc) + rel

    abs_time = parse_absolute_time(input_str, tz_name)
    if abs_time:
        return abs_time

    return None




def parse_relative_time(duration_str: str) -> Optional[timedelta]:
    """Parse relative time like '10m', '2h', '1d', '1w', '1h30m', '45s'. None when invalid or absurdly large."""
    try:
        return _parse_relative_time(duration_str)
    except (OverflowError, ValueError):
        return None


def parse_time_input(input_str: str, tz_name: str = "UTC") -> Optional[datetime]:
    """Parse any user time input (relative first, then absolute) to an aware UTC datetime, or None."""
    try:
        return _parse_time_input(input_str, tz_name)
    except (OverflowError, ValueError):
        return None
