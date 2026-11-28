"""
Gates storage: one guild_gates row per server holds the configGate (`config_gates`, module -> bool) and the
commandGate (`command_modules` / `command_commands`, each rule {enabled, allowed_channels, disallowed_channels}).
Write only through utils/gates.py (it invalidates GuildRegistry, CommandGate and module config caches).
"""

import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("dexel.db")


def _as_dict(val: Any) -> Dict[str, Any]:
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return {}
    return val if isinstance(val, dict) else {}


def _rules_row(row: Any, guild_id: Optional[int] = None) -> Dict[str, Any]:
    if not row:
        return {"guild_id": guild_id, "modules": {}, "commands": {}, "updated_at": None}
    return {
        "guild_id": row["guild_id"],
        "modules": _as_dict(row["command_modules"]),
        "commands": _as_dict(row["command_commands"]),
        "updated_at": row["updated_at"],
    }


class CommandRulesMixin:
    pool: Any

    # ------------------------------------------------------------------ commandGate
    async def get_guild_command_rules(self, guild_id: int) -> Dict[str, Any]:
        """The command and module rules of a guild (empty when none are set)."""
        row = await self.pool.fetchrow(
            "SELECT guild_id, command_modules, command_commands, updated_at FROM guild_gates WHERE guild_id = $1",
            guild_id,
        )
        return _rules_row(row, guild_id)

    async def update_guild_command_rules(
        self,
        guild_id: int,
        modules: Optional[Dict[str, Any]] = None,
        commands: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Upsert command and module rules. Merges top-level keys atomically in SQL; a key mapped to None is removed."""
        # One stored shape: a bare true/false from the API becomes {"enabled": ...}.
        def _shape(v: Any) -> Any:
            return {"enabled": v} if isinstance(v, bool) else v

        mod_set = {k: _shape(v) for k, v in (modules or {}).items() if v is not None}
        mod_del = [k for k, v in (modules or {}).items() if v is None]
        cmd_set = {k: _shape(v) for k, v in (commands or {}).items() if v is not None}
        cmd_del = [k for k, v in (commands or {}).items() if v is None]

        row = await self.pool.fetchrow(
            """
            INSERT INTO guild_gates (guild_id, command_modules, command_commands, updated_at)
            VALUES ($1, $2::jsonb, $3::jsonb, NOW())
            ON CONFLICT (guild_id) DO UPDATE
            SET command_modules = (guild_gates.command_modules || $2::jsonb) - $4::text[],
                command_commands = (guild_gates.command_commands || $3::jsonb) - $5::text[],
                updated_at = NOW()
            RETURNING guild_id, command_modules, command_commands, updated_at
            """,
            guild_id,
            json.dumps(mod_set),
            json.dumps(cmd_set),
            mod_del,
            cmd_del,
        )
        return _rules_row(row)

    async def set_module_command_enabled(self, guild_id: int, module: str, enabled: bool) -> Dict[str, Any]:
        """Flip a module's commandGate without discarding its channel allow/deny lists."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO guild_gates (guild_id, command_modules, updated_at)
            VALUES ($1, jsonb_build_object($2::text, jsonb_build_object('enabled', $3::boolean)), NOW())
            ON CONFLICT (guild_id) DO UPDATE
            SET command_modules = jsonb_set(
                    guild_gates.command_modules,
                    ARRAY[$2::text],
                    CASE
                        WHEN jsonb_typeof(guild_gates.command_modules -> $2::text) = 'object'
                            THEN (guild_gates.command_modules -> $2::text) || jsonb_build_object('enabled', $3::boolean)
                        ELSE jsonb_build_object('enabled', $3::boolean)
                    END
                ),
                updated_at = NOW()
            RETURNING guild_id, command_modules, command_commands, updated_at
            """,
            guild_id,
            module,
            bool(enabled),
        )
        return _rules_row(row)

    async def get_all_guild_command_rules(self) -> List[Dict[str, Any]]:
        """Every guild's command and module rules, for warming the CommandGate cache at startup."""
        rows = await self.pool.fetch(
            "SELECT guild_id, command_modules, command_commands, updated_at FROM guild_gates "
            "WHERE command_modules <> '{}'::jsonb OR command_commands <> '{}'::jsonb"
        )
        return [_rules_row(r) for r in rows]

    # ------------------------------------------------------------------ configGate
    async def get_guild_config_gate_status(self, guild_id: int) -> Dict[str, bool]:
        """Every configGate of a guild; a missing row or key falls back to the catalog default."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS

        gates = _as_dict(await self.pool.fetchval("SELECT config_gates FROM guild_gates WHERE guild_id = $1", guild_id))
        return {key: bool(gates.get(key, default)) for key, default in CONFIG_GATE_DEFAULTS.items()}

    async def get_config_gate(self, guild_id: int, module: str) -> bool:
        """Resolve a single configGate (catalog default when unset)."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS

        val = await self.pool.fetchval(
            "SELECT (config_gates->>$2)::boolean FROM guild_gates WHERE guild_id = $1", guild_id, module)
        return bool(val) if val is not None else CONFIG_GATE_DEFAULTS.get(module, False)

    async def update_guild_config_gate(self, guild_id: int, **gates: bool) -> Dict[str, bool]:
        """Set configGate states. Only catalog modules with a configGate are accepted. Callers outside the DB layer
        use utils.gates.set_config_gate so caches are invalidated."""
        from utils.command_gate import CONFIG_GATE_DEFAULTS

        unknown = [k for k in gates if k not in CONFIG_GATE_DEFAULTS]
        if unknown:
            raise ValueError(f"Unknown configGate key(s): {', '.join(sorted(unknown))}")
        if gates:
            await self.pool.execute(
                """
                INSERT INTO guild_gates (guild_id, config_gates, updated_at)
                VALUES ($1, $2::jsonb, NOW())
                ON CONFLICT (guild_id) DO UPDATE
                SET config_gates = guild_gates.config_gates || $2::jsonb, updated_at = NOW()
                """,
                guild_id,
                json.dumps({k: bool(v) for k, v in gates.items()}),
            )
        return await self.get_guild_config_gate_status(guild_id)

    async def get_all_guild_config_gates(self) -> List[Dict[str, Any]]:
        """Every stored configGate, for warming the GuildRegistry at startup."""
        rows = await self.pool.fetch(
            "SELECT guild_id, config_gates, updated_at FROM guild_gates WHERE config_gates <> '{}'::jsonb")
        return [{"guild_id": r["guild_id"], "gates": _as_dict(r["config_gates"]), "updated_at": r["updated_at"]}
                for r in rows]
