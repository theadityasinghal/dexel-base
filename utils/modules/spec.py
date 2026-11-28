"""Declarative description of a module's settings: one ``ModuleSpec`` per module.

A spec names the module's config table and its fields (type, default, bounds, label). The generic
DB accessor (``utils/db/mixins/module_config.py``), the setup panel toolkit (``utils/modules/panel.py``)
and 1-click setup (``utils/modules/stage.py``) all read it, so a field is declared once.

Specs live in ``utils/modules/specs/<module>.py`` (not under ``cogs/``, which the extension loader walks).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field as dc_field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

FIELD_KINDS = {"channel", "channels", "role", "roles", "users", "int", "bool", "text", "emoji", "choice", "json", "topics"}
_ID_LIST_KINDS = {"channels", "roles", "users"}
_ID_KINDS = {"channel", "role"}


class FieldError(ValueError):
    """A value a member typed that does not fit the field; the message is shown as-is."""


TOPIC_TEXT_MAX = 100   # Discord SelectOption label / description limit


def clean_topics(raw: Any) -> list:
    """Stored topics as a list of {heading, subheading}, dropping anything malformed (never raises)."""
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            heading = str(item.get("heading") or "").strip()
            if heading:
                out.append({"heading": heading[:TOPIC_TEXT_MAX],
                            "subheading": str(item.get("subheading") or "").strip()[:TOPIC_TEXT_MAX]})
    return out


def validate_topics(value: Any, limit: int = 10, max_len: int = TOPIC_TEXT_MAX, label: str = "Topics") -> list:
    """Member-typed topics; raises FieldError with a message that says how to fix it."""
    if not isinstance(value, (list, tuple)):
        raise FieldError(f"{label} must be a list.")
    if len(value) > limit:
        raise FieldError(f"{label} can hold at most {limit}. Remove one first.")
    out, seen = [], set()
    for n, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            raise FieldError(f"Topic {n} needs a heading.")
        heading = " ".join(str(item.get("heading") or "").split())
        sub = " ".join(str(item.get("subheading") or "").split())
        if not heading:
            raise FieldError(f"Topic {n} needs a heading.")
        if len(heading) > max_len:
            raise FieldError(f"Topic {n}'s heading can be at most {max_len} characters.")
        if len(sub) > max_len:
            raise FieldError(f"Topic {n}'s subheading can be at most {max_len} characters.")
        if heading.lower() in seen:
            raise FieldError(f"Two topics are called \"{heading}\". Give each topic its own heading.")
        seen.add(heading.lower())
        out.append({"heading": heading, "subheading": sub})
    return out


@dataclass(frozen=True)
class Field:
    key: str                      # column name (and config dict key)
    kind: str                     # one of FIELD_KINDS
    label: str
    default: Any = None
    min: Optional[int] = None     # int bounds, or max list length for channels/roles via `max`
    max: Optional[int] = None
    choices: Tuple[Tuple[str, str], ...] = ()   # (value, label) for kind="choice"
    max_len: Optional[int] = None
    scope: str = "server"         # "server" | "personal"
    keep_on_reset: bool = False   # e.g. the channel survives "Reset settings"
    allow_empty: bool = False     # text that may be cleared (stored as "")
    help: str = ""

    def __post_init__(self) -> None:
        if self.kind not in FIELD_KINDS:
            raise ValueError(f"Unknown field kind {self.kind!r} for {self.key}")
        if self.scope not in ("server", "personal"):
            raise ValueError(f"Unknown scope {self.scope!r} for {self.key}")

    def default_value(self) -> Any:
        if isinstance(self.default, dict):
            return dict(self.default)
        return list(self.default) if isinstance(self.default, (list, tuple)) else self.default

    # --- DB <-> python ---
    def from_db(self, raw: Any) -> Any:
        if raw is None:
            return self.default_value()
        if self.kind == "topics":     # a JSONB list of {heading, subheading} (tickets)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    return []
            return clean_topics(raw) if isinstance(raw, list) else []
        if self.kind == "json":       # a JSONB object the module validates itself (e.g. starting values)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    return self.default_value()
            return dict(raw) if isinstance(raw, dict) else self.default_value()
        if self.kind in _ID_LIST_KINDS:
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    return []
            if not isinstance(raw, (list, tuple, set)):
                return []
            out = []
            for v in raw:
                try:
                    out.append(int(v))
                except (TypeError, ValueError):
                    pass
            return out
        if self.kind in _ID_KINDS:
            try:
                return int(raw)
            except (TypeError, ValueError):
                return None
        if self.kind == "int":
            try:
                return int(raw)
            except (TypeError, ValueError):
                return self.default_value()
        if self.kind == "bool":
            return bool(raw)
        return str(raw)

    def to_db(self, value: Any) -> Any:
        """Validated value in the shape asyncpg expects for this column."""
        value = self.validate(value)
        if self.kind in _ID_LIST_KINDS or self.kind in ("json", "topics"):
            return json.dumps(value)
        return value

    def validate(self, value: Any) -> Any:
        """Coerce a python value; raises FieldError with a member-facing message."""
        if value is None:
            if self.kind in _ID_LIST_KINDS:
                return []
            if self.kind == "topics":
                return []
            return {} if self.kind == "json" else None
        if self.kind == "topics":
            return validate_topics(value, self.max or 10, self.max_len or 100, self.label)
        if self.kind == "json":
            if not isinstance(value, dict):
                raise FieldError(f"{self.label} must be a set of values.")
            return dict(value)
        if self.kind in _ID_LIST_KINDS:
            if not isinstance(value, (list, tuple, set)):
                raise FieldError(f"{self.label} must be a list.")
            ids = []
            for v in value:
                try:
                    ids.append(int(v))
                except (TypeError, ValueError):
                    raise FieldError(f"{self.label} has an invalid ID.")
            if self.max is not None and len(ids) > self.max:
                raise FieldError(f"{self.label} can hold at most {self.max}.")
            return ids
        if self.kind in _ID_KINDS:
            try:
                return int(value)
            except (TypeError, ValueError):
                raise FieldError(f"{self.label} has an invalid ID.")
        if self.kind == "int":
            try:
                n = int(str(value).strip())
            except (TypeError, ValueError):
                raise FieldError(f"{self.label} must be a whole number.")
            if (self.min is not None and n < self.min) or (self.max is not None and n > self.max):
                raise FieldError(f"{self.label} must be between {self.min} and {self.max}.")
            return n
        if self.kind == "bool":
            return bool(value)
        if self.kind == "choice":
            v = str(value)
            if v not in {c[0] for c in self.choices}:
                raise FieldError(f"{self.label} must be one of: {', '.join(c[1] for c in self.choices)}.")
            return v
        text = str(value).strip()
        if not text and self.allow_empty:
            return ""
        if not text:
            raise FieldError(f"{self.label} can't be empty.")
        if self.max_len is not None and len(text) > self.max_len:
            raise FieldError(f"{self.label} can be at most {self.max_len} characters.")
        return text


@dataclass
class ModuleSpec:
    key: str                          # MODULE_CATALOG key and configGate name
    title: str
    table: Optional[str]              # one row per guild (`guild_id` PK); None for modules with no config row
    setup_command: str                # e.g. "starboard setup"; also its permissions.json key
    fields: Sequence[Field] = ()
    archetype: str = "config"         # config | collection | personal | premium
    has_gate: bool = True
    gate: Optional[str] = None        # configGate key when it differs from `key` (AFK -> "user")
    has_updated_at: bool = True
    gate_needs_ready: bool = True    # False: the module can be on before is_ready (e.g. AI's /chat)
    cog_names: Tuple[str, ...] = ()   # cogs whose invalidate_config_cache(guild_id) must run after a write
    is_ready: Optional[Callable[[Dict[str, Any]], bool]] = None
    stage: Any = None                 # utils.modules.stage.TargetStage
    _by_key: Dict[str, Field] = dc_field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._by_key = {f.key: f for f in self.fields}
        if len(self._by_key) != len(self.fields):
            raise ValueError(f"Duplicate field keys in spec {self.key}")

    @property
    def gate_key(self) -> str:
        return self.gate or self.key

    def field(self, key: str) -> Field:
        return self._by_key[key]

    def server_fields(self) -> List[Field]:
        return [f for f in self.fields if f.scope == "server"]

    def defaults(self) -> Dict[str, Any]:
        return {f.key: f.default_value() for f in self.server_fields()}

    def reset_values(self) -> Dict[str, Any]:
        return {f.key: f.default_value() for f in self.server_fields() if not f.keep_on_reset}

    def ready(self, cfg: Dict[str, Any]) -> bool:
        return bool(self.is_ready(cfg)) if self.is_ready else True
