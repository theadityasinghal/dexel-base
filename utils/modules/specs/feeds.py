"""Feeds spec: a collection module (a list of subscriptions), so no config row and no 1-click stage."""

from __future__ import annotations

from utils.modules.spec import ModuleSpec

SPEC = ModuleSpec(
    key="feeds",
    title="Feeds",
    table=None,
    setup_command="feeds",
    archetype="collection",
)
