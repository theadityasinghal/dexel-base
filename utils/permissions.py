"""
utils/permissions.py — Loader and checker for resources/permissions.json.

resources/permissions.json is the single source of truth for who may run each slash command,
component action, agent tool and REST route. Code never hardcodes a permission; it asks here:

    allowed, reason = check(member, "giveaways", "commands", "giveaway end", record_owner_id=host_id)

Slash commands use the ``require_perm`` decorator. The file is validated at import time, so a typo
in a perm name or a dangling ``same_as`` fails fast at startup instead of silently allowing access.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Optional, Tuple

import discord
from discord import app_commands

PERMISSIONS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "resources", "permissions.json")
KINDS = ("commands", "components", "api", "tools")
_VALID_PERMS = frozenset(discord.Permissions.VALID_FLAGS.keys())


class PermissionDenied(app_commands.CheckFailure):
    """Raised by ``require_perm`` when the member fails the rule. ``str()`` is user-facing."""


@dataclass(frozen=True)
class Rule:
    public: bool = False
    bot_owner_only: bool = False
    any_of: FrozenSet[str] = field(default_factory=frozenset)
    allow_record_owner: bool = False
    note: str = ""
    owner_label: str = "the owner of this item"


class PermissionsSpec:
    def __init__(self, data: Dict[str, Any]) -> None:
        self.data = data
        self.levels: Dict[str, Dict[str, Any]] = data.get("levels", {})
        self.modules: Dict[str, Dict[str, Any]] = data.get("modules", {})
        self.default: Any = data.get("default", "everyone")
        self.bypass = frozenset(data.get("bypass", []))
        self._cache: Dict[Tuple[str, str, str], Rule] = {}
        self._validate()

    # ---------- validation ----------
    def _validate(self) -> None:
        for name, lvl in self.levels.items():
            for p in lvl.get("any_of", []):
                if p not in _VALID_PERMS:
                    raise ValueError(f"permissions.json: level '{name}' uses unknown permission '{p}'")
        self._validate_rule(self.default, "default")
        for mod, spec in self.modules.items():
            if "default" in spec:
                self._validate_rule(spec["default"], f"{mod}.default")
            for kind in KINDS:
                for key in spec.get(kind, {}) or {}:
                    # Resolving every entry catches unknown levels, perms and broken same_as chains.
                    self.resolve(mod, kind, key)

    def _validate_rule(self, raw: Any, where: str) -> None:
        if isinstance(raw, str):
            if raw not in self.levels:
                raise ValueError(f"permissions.json: {where} uses unknown level '{raw}'")
            return
        if not isinstance(raw, dict):
            raise ValueError(f"permissions.json: {where} must be a level name or an object")
        if "level" in raw and raw["level"] not in self.levels:
            raise ValueError(f"permissions.json: {where} uses unknown level '{raw['level']}'")
        for p in raw.get("any_of", []):
            if p not in _VALID_PERMS:
                raise ValueError(f"permissions.json: {where} uses unknown permission '{p}'")

    # ---------- resolution ----------
    def resolve(self, module: str, kind: str, key: str) -> Rule:
        cache_key = (module, kind, key)
        if cache_key in self._cache:
            return self._cache[cache_key]
        rule = self._resolve(module, kind, key, seen=set())
        self._cache[cache_key] = rule
        return rule

    def _resolve(self, module: str, kind: str, key: str, seen: set) -> Rule:
        if (module, kind, key) in seen:
            raise ValueError(f"permissions.json: same_as cycle at {module}.{kind}.{key}")
        seen.add((module, kind, key))

        mod = self.modules.get(module)
        if mod is None:
            raise KeyError(f"permissions.json: unknown module '{module}'")
        if kind not in KINDS:
            raise KeyError(f"permissions.json: unknown kind '{kind}'")
        raw = (mod.get(kind) or {}).get(key)
        if raw is None:
            raw = mod.get("default", self.default)
        where = f"{module}.{kind}.{key}"
        self._validate_rule(raw, where)

        if isinstance(raw, dict) and "same_as" in raw:
            target = raw["same_as"]
            t_kind, _, t_key = target.partition(".")
            t_module = module
            if ":" in t_kind:
                t_module, t_kind = t_kind.split(":", 1)
            if t_kind not in KINDS or t_key not in ((self.modules.get(t_module) or {}).get(t_kind) or {}):
                raise ValueError(f"permissions.json: {where} same_as points at missing '{target}'")
            base = self._resolve(t_module, t_kind, t_key, seen)
            note = raw.get("note") or base.note
            return Rule(base.public, base.bot_owner_only, base.any_of, base.allow_record_owner, note, base.owner_label)

        return self._compile(raw)

    def _compile(self, raw: Any) -> Rule:
        if isinstance(raw, str):
            raw = {"level": raw}
        level = self.levels.get(raw.get("level", ""), {}) if raw.get("level") else {}
        any_of = frozenset(raw.get("any_of", [])) | frozenset(level.get("any_of", []))
        return Rule(
            public=bool(level.get("public")) and not raw.get("any_of") and not raw.get("allow_record_owner"),
            bot_owner_only=bool(level.get("bot_owner_only")),
            any_of=any_of,
            allow_record_owner=bool(raw.get("allow_record_owner")),
            note=str(raw.get("note") or level.get("note") or ""),
            owner_label=str(raw.get("owner_label") or "the owner of this item"),
        )


def _load() -> PermissionsSpec:
    with open(PERMISSIONS_PATH, "r", encoding="utf-8") as fh:
        return PermissionsSpec(json.load(fh))


SPEC = _load()


def _owner_id() -> int:
    try:
        from config import config
        return int(config.OWNER_ID)
    except Exception:
        return 0


def _pretty(perm: str) -> str:
    label = (SPEC.data.get("labels") or {}).get(perm)
    return label or perm.replace("_", " ").replace("guild", "server").title()


def describe(rule: Rule) -> str:
    """Short human text for a rule, e.g. 'Manage Server or Manage Events, or the host'."""
    if rule.bot_owner_only:
        return "Dexel's owner"
    if rule.public:
        return "Everyone"
    text = _perm_list(rule)
    if rule.allow_record_owner:
        text += f", or {rule.owner_label}"
    return text


def _perm_list(rule: Rule) -> str:
    parts = sorted(_pretty(p) for p in rule.any_of)
    return " or ".join(parts) if parts else "Administrator"


def check(
    member: Any,
    module: str,
    kind: str,
    key: str,
    *,
    record_owner_id: Optional[int] = None,
    channel: Any = None,
) -> Tuple[bool, str]:
    """Return (allowed, reason). ``channel`` switches to channel-level permissions."""
    rule = SPEC.resolve(module, kind, key)
    user_id = getattr(member, "id", None)
    owner_id = _owner_id()

    if rule.bot_owner_only:
        return (user_id == owner_id, "Only Dexel's owner can do this.")
    if rule.public:
        return True, ""
    if "bot_owner" in SPEC.bypass and user_id is not None and user_id == owner_id:
        return True, ""

    guild = getattr(member, "guild", None)
    if "guild_owner" in SPEC.bypass and guild is not None and getattr(guild, "owner_id", None) == user_id:
        return True, ""

    perms = None
    if channel is not None and hasattr(channel, "permissions_for"):
        try:
            perms = channel.permissions_for(member)
        except Exception:
            perms = None
    if perms is None:
        perms = getattr(member, "guild_permissions", None)

    if perms is not None:
        if "administrator" in SPEC.bypass and getattr(perms, "administrator", False):
            return True, ""
        if any(getattr(perms, p, False) for p in rule.any_of):
            return True, ""

    if rule.allow_record_owner and record_owner_id is not None and user_id == record_owner_id:
        return True, ""

    if rule.allow_record_owner:
        return False, f"Only {rule.owner_label} or members with **{_perm_list(rule)}** can do this."
    return False, f"You need **{_perm_list(rule)}** to do this."


def require_perm(module: str, key: str, kind: str = "commands"):
    """app_commands check decorator backed by permissions.json."""

    rule = SPEC.resolve(module, kind, key)

    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild is None:
            return True  # DM/guild requirements are handled by require_bot_in_guild
        if rule.allow_record_owner:
            # The record (e.g. which giveaway) is only known inside the command body,
            # which must call check(..., record_owner_id=...) itself.
            return True
        allowed, reason = check(interaction.user, module, kind, key)
        if not allowed:
            raise PermissionDenied(reason)
        return True

    return app_commands.check(predicate)


def describe_key(module: str, key: str, kind: str = "commands") -> str:
    """Human text for one entry, for help pages and docs."""
    return describe(SPEC.resolve(module, kind, key))


def as_public_dict() -> Dict[str, Any]:
    """Raw spec for GET /api/public/permissions."""
    return SPEC.data
