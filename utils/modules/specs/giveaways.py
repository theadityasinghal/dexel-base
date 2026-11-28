"""Giveaways spec. No config table: every setting belongs to a single giveaway (/giveaway create).

The target stage is only the configGate (on by default). The panel hides the 1-click row because
it would do exactly what Turn on does.
"""

from __future__ import annotations

from utils.modules.spec import ModuleSpec
from utils.modules.stage import TargetStage, gate_item

SPEC = ModuleSpec(
    key="giveaways",
    title="Giveaways",
    table=None,
    setup_command="giveaway setup",
    gate_needs_ready=False,
    stage=TargetStage(items=(gate_item("giveaways", "Giveaways"),)),
)
