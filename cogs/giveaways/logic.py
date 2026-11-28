"""
cogs/giveaways/logic.py — Pure giveaway rules: limits, validation, durations, tickets, eligibility, draws.

Nothing here talks to Discord or the database, so it is shared by the slash commands, the setup
wizard and the tests.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from discord.ext import commands

# ---------- Limits (single source for wizard, /giveaway edit and the API) ----------
PRIZE_MAX = 200
CLAIM_INFO_MAX = 1000
WINNERS_MIN, WINNERS_MAX = 1, 20
DURATION_MIN_S, DURATION_MAX_S = 30, 90 * 86400
DECISION_MIN_S, DECISION_MAX_S = 60, 7 * 86400
MULTIPLIER_MIN, MULTIPLIER_MAX = 2, 10
MULTIPLIER_ROLES_MAX = 10
RULES_MAX, RULE_LEN_MAX = 5, 200
MIN_POINTS_MAX = 1_000_000
AGE_DAYS_MAX = 3650
PARTICIPANTS_MAX = 1_000_000

STANDARD = "standard"
SPLIT_OR_STEAL = "split_or_steal"
GIVEAWAY_TYPES = (STANDARD, SPLIT_OR_STEAL)

# Status groups
SCHEDULED = "scheduled"
OPEN = ("active", "paused")
EDITABLE = (SCHEDULED, "active", "paused")
DRAWING = ("concluding", "resolving")
FINISHED = ("ended", "cancelled")

_rng = secrets.SystemRandom()


# ---------- Durations ----------
_DURATION_RE = re.compile(
    r"^(?:(\d+)\s*d)?\s*,?\s*(?:(\d+)\s*h)?\s*,?\s*(?:(\d+)\s*m)?\s*,?\s*(?:(\d+)\s*s)?$",
    re.IGNORECASE,
)


def parse_duration(duration_str: str) -> Optional[timedelta]:
    """Parse '10m', '2h', '1d', '1w', '1h30m', '5 mins', '2 hours', '+30m', '-15m'. None if invalid or absurd."""
    if not duration_str:
        return None
    clean = duration_str.strip()
    negative = clean.startswith("-")
    if clean[:1] in "+-":
        clean = clean[1:]
    if len(clean) > 32:
        return None
    match = _DURATION_RE.match(clean.strip())
    if match and any(match.groups()):
        days, hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
        total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    else:
        # Weeks and long unit names ("1w", "5 mins", "2 hours") via the shared parser.
        from utils.time_parser import parse_relative_time

        loose = parse_relative_time(clean.replace(",", " ").strip())
        if loose is None:
            return None
        total = int(loose.total_seconds())
    # Anything beyond 10 years is a typo; also keeps datetime arithmetic from overflowing.
    if total <= 0 or total > 3650 * 86400:
        return None
    return timedelta(seconds=-total if negative else total)


def format_duration(td: timedelta) -> str:
    total = int(td.total_seconds())
    if total <= 0:
        return "0s"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts = [f"{v}{u}" for v, u in ((days, "d"), (hours, "h"), (minutes, "m")) if v > 0]
    if seconds and not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts) or "0s"


# ---------- Validation ----------
@dataclass
class GiveawayParams:
    prize: str
    duration_s: int
    winner_count: int = 1
    giveaway_type: str = STANDARD
    decision_s: int = 86400
    max_participants: Optional[int] = None
    min_points: int = 0
    min_account_age: int = 0
    min_server_age: int = 0
    ticket_multipliers: Dict[str, int] = field(default_factory=dict)
    custom_rules: List[str] = field(default_factory=list)
    claim_info: str = ""


def validate_fields(p: GiveawayParams) -> List[Tuple[str, str]]:
    """User-facing problems as (field, message) pairs; field is a GiveawayParams name (each one is shown
    under its field). Empty means valid. Normalizes p in place."""
    problems: List[Tuple[str, str]] = []
    add = lambda field, msg: problems.append((field, msg))  # noqa: E731
    p.prize = (p.prize or "").strip()
    if not p.prize:
        add("prize", "Add a prize.")
    elif len(p.prize) > PRIZE_MAX:
        add("prize", f"Keep the prize under {PRIZE_MAX} characters.")

    if p.giveaway_type not in GIVEAWAY_TYPES:
        add("giveaway_type", "Pick a standard or Split or Steal giveaway.")
    if p.giveaway_type == SPLIT_OR_STEAL:
        p.winner_count = 2
        if not (DECISION_MIN_S <= p.decision_s <= DECISION_MAX_S):
            add("decision_s", "The decision window must be between 1 minute and 7 days.")
    elif not (WINNERS_MIN <= p.winner_count <= WINNERS_MAX):
        add("winner_count", f"Pick between {WINNERS_MIN} and {WINNERS_MAX} winners.")

    if not (DURATION_MIN_S <= p.duration_s <= DURATION_MAX_S):
        add("duration_s", "The giveaway must run between 30 seconds and 90 days. Use a time like 30m, 2h or 1d.")

    if p.max_participants is not None:
        if p.max_participants <= 0:
            p.max_participants = None
        elif p.max_participants > PARTICIPANTS_MAX:
            add("max_participants", f"The member limit can be at most {PARTICIPANTS_MAX:,}.")
        elif p.max_participants < p.winner_count:
            add("max_participants", "The member limit can't be lower than the number of winners.")

    if not (0 <= p.min_points <= MIN_POINTS_MAX):
        add("min_points", f"Activity points must be between 0 and {MIN_POINTS_MAX:,}.")
    if not (0 <= p.min_account_age <= AGE_DAYS_MAX):
        add("min_account_age", f"Account age must be between 0 and {AGE_DAYS_MAX} days.")
    if not (0 <= p.min_server_age <= AGE_DAYS_MAX):
        add("min_server_age", f"Server membership must be between 0 and {AGE_DAYS_MAX} days.")

    mults: Dict[str, int] = {}
    for rid, val in (p.ticket_multipliers or {}).items():
        try:
            v = int(val)
        except (TypeError, ValueError):
            add("ticket_multipliers", "Bonus entries must be whole numbers.")
            break
        if not (MULTIPLIER_MIN <= v <= MULTIPLIER_MAX):
            add("ticket_multipliers", f"Bonus entries must be between {MULTIPLIER_MIN}x and {MULTIPLIER_MAX}x.")
            break
        mults[str(int(rid))] = v
    if len(mults) > MULTIPLIER_ROLES_MAX:
        add("ticket_multipliers", f"Use at most {MULTIPLIER_ROLES_MAX} bonus entry roles.")
    p.ticket_multipliers = mults

    rules = [str(r).strip() for r in (p.custom_rules or []) if str(r).strip()]
    if len(rules) > RULES_MAX:
        add("custom_rules", f"Use at most {RULES_MAX} rules.")
    if any(len(r) > RULE_LEN_MAX for r in rules):
        add("custom_rules", f"Keep each rule under {RULE_LEN_MAX} characters.")
    p.custom_rules = rules[:RULES_MAX]

    p.claim_info = (p.claim_info or "").strip()
    if len(p.claim_info) > CLAIM_INFO_MAX:
        add("claim_info", f"Keep the claim instructions under {CLAIM_INFO_MAX} characters.")
    return problems


def validate_params(p: GiveawayParams) -> List[str]:
    """Returns a list of user-facing problems. Empty means valid. Normalizes p in place."""
    return [message for _, message in validate_fields(p)]


# ---------- Tickets & eligibility ----------
def parse_multipliers(raw: Any) -> Dict[str, int]:
    import json

    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    out: Dict[str, int] = {}
    for k, v in (raw or {}).items():
        try:
            out[str(k)] = max(1, min(MULTIPLIER_MAX, int(v)))
        except (TypeError, ValueError):
            continue
    return out


def compute_tickets(role_ids: Iterable[int], multipliers: Dict[str, int]) -> Tuple[int, Optional[str]]:
    """Highest matching bonus wins (bonuses don't stack). Returns (tickets, matched_role_id)."""
    best, best_role = 1, None
    for rid in role_ids:
        v = multipliers.get(str(rid))
        if v and v > best:
            best, best_role = v, str(rid)
    return best, best_role


def check_eligibility(
    giveaway: Dict[str, Any],
    role_ids: Sequence[int],
    created_at: Optional[datetime],
    joined_at: Optional[datetime],
    points: float,
    now: Optional[datetime] = None,
) -> List[str]:
    """Entry requirements. Returns the unmet ones as user-facing lines. Checked at entry time only."""
    now = now or datetime.now(timezone.utc)
    fails: List[str] = []
    blocked = giveaway.get("blocked_role_id")
    if blocked and blocked in role_ids:
        fails.append(f"Members with <@&{blocked}> can't enter.")
    required = giveaway.get("required_role_id")
    if required and required not in role_ids:
        fails.append(f"You need the <@&{required}> role.")
    min_points = giveaway.get("min_points") or 0
    if min_points > 0 and points < min_points:
        fails.append(f"You have {points:.0f} activity points. You need {min_points} (last 30 days).")
    min_acc = giveaway.get("min_account_age") or 0
    if min_acc > 0:
        days = (now - created_at).days if created_at else 0
        if days < min_acc:
            fails.append(f"Your account is {days} days old. It needs to be {min_acc} days old.")
    min_srv = giveaway.get("min_server_age") or 0
    if min_srv > 0:
        if not joined_at:
            fails.append("We couldn't check when you joined this server.")
        else:
            days = (now - joined_at).days
            if days < min_srv:
                fails.append(f"You joined {days} days ago. You need to have been here {min_srv} days.")
    return fails


def calculate_win_probability(user_tickets: int, total_tickets: int, winners_count: int) -> Tuple[float, float]:
    """Estimated chance (%) and '1 in X'. Approximate: treats tickets as drawn one at a time."""
    if total_tickets <= 0 or user_tickets <= 0 or winners_count <= 0:
        return 0.0, 0.0
    p_loss = 1.0
    for i in range(winners_count):
        num = max(0, total_tickets - user_tickets - i)
        den = max(1, total_tickets - i)
        p_loss *= num / den
    p_win = max(0.0, min(1.0, 1.0 - p_loss))
    return round(p_win * 100.0, 1), (round(1.0 / p_win, 1) if p_win > 0 else 0.0)


# ---------- Draws ----------
def weighted_order(entries: Sequence[Tuple[int, int]], exclude: Iterable[int] = ()) -> List[int]:
    """
    A full random order of unique entrants, weighted by tickets (without replacement), using a
    cryptographic RNG. Callers walk the list and take the first N that are still valid members.
    """
    excluded = set(int(x) for x in exclude)
    pool = [(int(uid), max(1, int(t))) for uid, t in entries if int(uid) not in excluded]
    order: List[int] = []
    total = sum(t for _, t in pool)
    while pool:
        pick = _rng.uniform(0, total)
        acc = 0.0
        for idx, (uid, t) in enumerate(pool):
            acc += t
            if pick <= acc:
                break
        uid, t = pool.pop(idx)
        total -= t
        order.append(uid)
    return order


def split_steal_outcome(c1: Optional[str], c2: Optional[str]) -> str:
    """'both_split', 'p1_steals', 'p2_steals', 'both_steal' or 'no_decision'."""
    if c1 not in ("split", "steal") or c2 not in ("split", "steal"):
        return "no_decision"
    if c1 == "split" and c2 == "split":
        return "both_split"
    if c1 == "steal" and c2 == "split":
        return "p1_steals"
    if c1 == "split" and c2 == "steal":
        return "p2_steals"
    return "both_steal"


def reroll_plan(current_winners: Sequence[int], keep_ids: Iterable[int], winner_count: int) -> Tuple[List[int], int]:
    """(winners to keep, how many new winners to draw). Kept winners must be current winners."""
    current = [int(w) for w in current_winners]
    keep = [w for w in current if w in set(int(k) for k in keep_ids)]
    slots = max(0, max(winner_count, len(current)) - len(keep))
    return keep, slots


# ---------- Scheduled start ----------
START_MAX_S = 90 * 86400        # how far ahead a giveaway can be scheduled


def start_problem(starts_at: Optional[datetime], now: Optional[datetime] = None) -> Optional[str]:
    """Why a start time can't be used, or None. None as `starts_at` means 'start now'."""
    if starts_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    if starts_at <= now + timedelta(seconds=DURATION_MIN_S):
        return "Pick a start time at least a minute from now, or leave it empty to start now."
    if starts_at > now + timedelta(seconds=START_MAX_S):
        return "Giveaways can be scheduled at most 90 days ahead."
    return None


def parse_start(text: str, tz_name: str = "UTC", now: Optional[datetime] = None) -> Tuple[bool, Optional[datetime]]:
    """'now' / '' -> (True, None). 'in 3h', '3h', 'sat 20:00', '2026-12-01 18:00' -> (True, time). (False, None) if
    it can't be read."""
    raw = (text or "").strip().lower()
    if raw in ("", "now", "right now", "immediately"):
        return True, None
    now = now or datetime.now(timezone.utc)
    rel = parse_duration(raw[3:] if raw.startswith("in ") else raw)
    if rel is not None and rel.total_seconds() > 0:
        return True, now + rel
    from utils.time_parser import parse_time_input

    when = parse_time_input(text.strip(), tz_name)
    if when is None:
        return False, None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return True, when


# ---------- Display helpers ----------
COIN_ROW_MAX = 10


def coin_row(tickets: int, coin: str) -> str:
    """A member's entries as coins: up to 10 drawn, more as 'xN'."""
    tickets = max(0, int(tickets))
    if tickets <= COIN_ROW_MAX:
        return coin * tickets
    return f"{coin} x{tickets}"


def entries_word(n: int) -> str:
    return f"{n} entr{'y' if n == 1 else 'ies'}"


def members_word(n: int) -> str:
    return f"{n} member{'' if n == 1 else 's'}"


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
