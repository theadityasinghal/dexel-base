"""Generic per-guild module config access, driven by ``utils.modules`` specs.

``get_module_config`` returns every server field (defaults when no row exists) plus ``enabled`` read
from the configGate. ``update_module_config`` upserts any subset of fields. The gate is never written
here: use ``utils.gates.set_config_gate``.
"""

from typing import Any, Dict


class ModuleConfigMixin:
    pool: Any

    async def get_module_config(self, module: str, guild_id: int) -> Dict[str, Any]:
        from utils.modules import get_spec

        spec = get_spec(module)
        fields = spec.server_fields()
        row = None
        if spec.table and fields:
            row = await self.pool.fetchrow(
                f"SELECT {', '.join(f.key for f in fields)} FROM {spec.table} WHERE guild_id = $1",
                guild_id,
            )
        cfg: Dict[str, Any] = {"guild_id": guild_id}
        for f in fields:
            cfg[f.key] = f.from_db(row[f.key]) if row else f.default_value()
        if spec.has_gate:
            # The in-memory GuildRegistry is kept current by utils.gates (every write invalidates it); asking the
            # database here doubled the queries of every config read.
            registry = getattr(getattr(self, "bot", None), "guild_registry", None)
            if registry is not None:
                cfg["enabled"] = await registry.is_config_active(guild_id, spec.gate_key)
            else:
                cfg["enabled"] = await self.get_config_gate(guild_id, spec.gate_key)
        return cfg

    async def update_module_config(self, module: str, guild_id: int, **values: Any) -> None:
        """Upsert fields. Unknown keys and ``enabled`` raise; bad values raise FieldError."""
        from utils.modules import get_spec

        spec = get_spec(module)
        if "enabled" in values:
            raise ValueError("The configGate is written through utils.gates.set_config_gate, not here.")
        if not values:
            return
        if not spec.table:
            raise ValueError(f"{module} has no config table.")
        server_keys = {f.key for f in spec.server_fields()}
        unknown = set(values) - server_keys
        if unknown:
            raise ValueError(f"Unknown {module} fields: {', '.join(sorted(unknown))}")

        keys = list(values)
        params = [guild_id] + [spec.field(k).to_db(values[k]) for k in keys]
        placeholders = ", ".join(f"${i}" for i in range(1, len(params) + 1))
        sets = [f"{k} = EXCLUDED.{k}" for k in keys]
        if spec.has_updated_at:
            sets.append("updated_at = NOW()")
        await self.pool.execute(
            f"INSERT INTO {spec.table} (guild_id, {', '.join(keys)}) VALUES ({placeholders}) "
            f"ON CONFLICT (guild_id) DO UPDATE SET {', '.join(sets)}",
            *params,
        )

    async def reset_module_config(self, module: str, guild_id: int) -> None:
        """Restore spec defaults (fields marked keep_on_reset stay). Does not touch the gate."""
        from utils.modules import get_spec

        await self.update_module_config(module, guild_id, **get_spec(module).reset_values())
