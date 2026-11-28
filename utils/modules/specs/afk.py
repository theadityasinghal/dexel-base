"""AFK spec. Its configGate is the "user" module's (MODULE_CATALOG "user"), and every setting is personal:
they live in ``user_settings.afk_*`` (one row per user, every server), read and written through the AFK mixin.
"""

from __future__ import annotations

from utils.modules.spec import Field, ModuleSpec

SPEC = ModuleSpec(
    key="afk",
    title="AFK",
    table=None,
    setup_command="afk setup",
    archetype="personal",
    gate="user",
    fields=(
        Field("embed_title", "text", "Notice title", default=None, max_len=100, allow_empty=True,
              scope="personal", help="{user} is replaced with your name"),
        Field("nick_change", "bool", "[AFK] in your nickname", default=True, scope="personal"),
        Field("notify_on_clear", "bool", "DM your mentions when you're back", default=True, scope="personal"),
    ),
)
