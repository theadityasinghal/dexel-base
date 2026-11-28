"""Module spec registry. ``get_spec("starboard")`` returns that module's ``ModuleSpec``.

Every module in ``utils/modules/specs/`` that exports ``SPEC`` is registered automatically.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Dict, List

from utils.modules.spec import Field, FieldError, ModuleSpec

_SPECS: Dict[str, ModuleSpec] = {}


def _load() -> Dict[str, ModuleSpec]:
    if not _SPECS:
        import utils.modules.specs as pkg

        for info in sorted(pkgutil.iter_modules(pkg.__path__), key=lambda i: i.name):
            spec = getattr(importlib.import_module(f"utils.modules.specs.{info.name}"), "SPEC", None)
            if spec is not None:
                _SPECS[spec.key] = spec
    return _SPECS


def get_spec(key: str) -> ModuleSpec:
    specs = _load()
    if key not in specs:
        raise KeyError(f"No ModuleSpec for module {key!r}")
    return specs[key]


def all_specs() -> List[ModuleSpec]:
    return list(_load().values())


__all__ = ["Field", "FieldError", "ModuleSpec", "get_spec", "all_specs"]
