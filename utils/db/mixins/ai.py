import asyncio
from datetime import datetime, timezone, date, timedelta
import json
import logging
from typing import Any, Dict, Optional, Tuple, List

import asyncpg

logger = logging.getLogger("dexel.db")


class AIMixin:
    pool: Any

    # --- AI Config & User Memory (Supabase) ---
    async def get_ai_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve AI configuration for a guild with safe defaults."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, pre_prompt,
                   tools_web_search, tools_admin, tools_moderation, tools_economy, tools_external,
                   vision_enabled, audio_enabled, allow_user_personal_providers, active_provider_slot,
                   reply_enabled
            FROM ai_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "channel_id": None,
                "pre_prompt": "",
                "tools_web_search": True,
                "tools_admin": True,
                "tools_moderation": True,
                "tools_economy": True,
                "tools_external": True,
                "vision_enabled": True,
                "audio_enabled": True,
                "allow_user_personal_providers": False,
                "active_provider_slot": None,
                "reply_enabled": True,
            }
        return {
            "channel_id": row["channel_id"],
            "pre_prompt": row["pre_prompt"] or "",
            "tools_web_search": row["tools_web_search"] if row["tools_web_search"] is not None else True,
            "tools_admin": row["tools_admin"] if row["tools_admin"] is not None else True,
            "tools_moderation": row["tools_moderation"] if row["tools_moderation"] is not None else True,
            "tools_economy": row["tools_economy"] if row["tools_economy"] is not None else True,
            "tools_external": row["tools_external"] if row["tools_external"] is not None else True,
            "vision_enabled": row["vision_enabled"] if row["vision_enabled"] is not None else True,
            "audio_enabled": row["audio_enabled"] if row["audio_enabled"] is not None else True,
            "allow_user_personal_providers": bool(row["allow_user_personal_providers"]) if row.get("allow_user_personal_providers") is not None else False,
            "active_provider_slot": row.get("active_provider_slot"),
            "reply_enabled": row["reply_enabled"] if row.get("reply_enabled") is not None else True,
        }

    async def set_ai_config(
        self,
        guild_id: int,
        channel_id: Optional[int] = None,
        pre_prompt: Optional[str] = None,
        tools_web_search: Optional[bool] = None,
        tools_admin: Optional[bool] = None,
        tools_moderation: Optional[bool] = None,
        tools_economy: Optional[bool] = None,
        tools_external: Optional[bool] = None,
        vision_enabled: Optional[bool] = None,
        audio_enabled: Optional[bool] = None,
        allow_user_personal_providers: Optional[bool] = None,
        active_provider_slot: Optional[int] = None,
        clear_active_provider_slot: bool = False,
        reply_enabled: Optional[bool] = None,
    ) -> None:
        """Upsert AI configuration for a guild."""
        current = await self.get_ai_config(guild_id)
        new_channel_id = channel_id if channel_id is not None else current["channel_id"]
        new_pre_prompt = pre_prompt if pre_prompt is not None else current["pre_prompt"]
        new_web = tools_web_search if tools_web_search is not None else current["tools_web_search"]
        new_admin = tools_admin if tools_admin is not None else current["tools_admin"]
        new_mod = tools_moderation if tools_moderation is not None else current["tools_moderation"]
        new_eco = tools_economy if tools_economy is not None else current["tools_economy"]
        new_ext = tools_external if tools_external is not None else current["tools_external"]
        new_vis = vision_enabled if vision_enabled is not None else current["vision_enabled"]
        new_aud = audio_enabled if audio_enabled is not None else current["audio_enabled"]
        new_allow_user = allow_user_personal_providers if allow_user_personal_providers is not None else current["allow_user_personal_providers"]
        new_reply = reply_enabled if reply_enabled is not None else current.get("reply_enabled", True)
        
        if clear_active_provider_slot:
            new_slot = None
        else:
            new_slot = active_provider_slot if active_provider_slot is not None else current["active_provider_slot"]

        await self.pool.execute(
            """
            INSERT INTO ai_config (
                guild_id, channel_id, pre_prompt,
                tools_web_search, tools_admin, tools_moderation, tools_economy, tools_external,
                vision_enabled, audio_enabled, allow_user_personal_providers, active_provider_slot,
                reply_enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            ON CONFLICT (guild_id)
            DO UPDATE SET
                channel_id = EXCLUDED.channel_id,
                pre_prompt = EXCLUDED.pre_prompt,
                tools_web_search = EXCLUDED.tools_web_search,
                tools_admin = EXCLUDED.tools_admin,
                tools_moderation = EXCLUDED.tools_moderation,
                tools_economy = EXCLUDED.tools_economy,
                tools_external = EXCLUDED.tools_external,
                vision_enabled = EXCLUDED.vision_enabled,
                audio_enabled = EXCLUDED.audio_enabled,
                allow_user_personal_providers = EXCLUDED.allow_user_personal_providers,
                active_provider_slot = EXCLUDED.active_provider_slot,
                reply_enabled = EXCLUDED.reply_enabled
            """,
            guild_id,
            new_channel_id,
            new_pre_prompt,
            new_web,
            new_admin,
            new_mod,
            new_eco,
            new_ext,
            new_vis,
            new_aud,
            new_allow_user,
            new_slot,
            new_reply,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_ai_config(guild_id)
        except Exception:
            pass

    async def unbind_ai_channel(self, guild_id: int) -> None:
        """Unbinds the designated AI channel for a guild."""
        await self.pool.execute(
            "UPDATE ai_config SET channel_id = NULL WHERE guild_id = $1",
            guild_id,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_ai_config(guild_id)
        except Exception:
            pass

    # --- Guild AI Providers (BYOK) ---
    async def get_guild_providers(self, guild_id: int) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, guild_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, created_at, updated_at
            FROM guild_ai_providers
            WHERE guild_id = $1
            ORDER BY slot_number ASC
            """,
            guild_id,
        )
        return [dict(r) for r in rows]

    async def get_guild_provider_slot(self, guild_id: int, slot_number: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            """
            SELECT id, guild_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, created_at, updated_at
            FROM guild_ai_providers
            WHERE guild_id = $1 AND slot_number = $2
            """,
            guild_id,
            slot_number,
        )
        return dict(row) if row else None

    async def set_guild_provider(
        self,
        guild_id: int,
        slot_number: int,
        provider_type: str,
        label: str,
        encrypted_key: str,
        model: str,
        base_url: Optional[str] = None,
        is_active: bool = True,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_ai_providers (
                guild_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
            ON CONFLICT (guild_id, slot_number)
            DO UPDATE SET
                provider_type = EXCLUDED.provider_type,
                label = EXCLUDED.label,
                encrypted_key = EXCLUDED.encrypted_key,
                model = EXCLUDED.model,
                base_url = EXCLUDED.base_url,
                is_active = EXCLUDED.is_active,
                updated_at = NOW()
            """,
            guild_id,
            slot_number,
            provider_type.lower().strip(),
            label.strip(),
            encrypted_key.strip(),
            model.strip(),
            base_url.strip() if base_url else None,
            is_active,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_ai_config(guild_id)
        except Exception:
            pass

    async def delete_guild_provider(self, guild_id: int, slot_number: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM guild_ai_providers WHERE guild_id = $1 AND slot_number = $2",
            guild_id,
            slot_number,
        )
        cfg = await self.get_ai_config(guild_id)
        if cfg.get("active_provider_slot") == slot_number:
            await self.set_ai_config(guild_id, clear_active_provider_slot=True)
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_ai_config(guild_id)
        except Exception:
            pass
        return "DELETE 1" in res

    async def set_guild_active_provider_slot(self, guild_id: int, slot_number: Optional[int]) -> None:
        await self.set_ai_config(guild_id, active_provider_slot=slot_number, clear_active_provider_slot=(slot_number is None))

    # --- User AI Providers (BYOK) ---
    async def get_user_providers(self, user_id: int) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, user_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, created_at, updated_at
            FROM user_ai_providers
            WHERE user_id = $1
            ORDER BY slot_number ASC
            """,
            user_id,
        )
        return [dict(r) for r in rows]

    async def get_user_provider_slot(self, user_id: int, slot_number: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            """
            SELECT id, user_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, created_at, updated_at
            FROM user_ai_providers
            WHERE user_id = $1 AND slot_number = $2
            """,
            user_id,
            slot_number,
        )
        return dict(row) if row else None

    async def set_user_provider(
        self,
        user_id: int,
        slot_number: int,
        provider_type: str,
        label: str,
        encrypted_key: str,
        model: str,
        base_url: Optional[str] = None,
        is_active: bool = True,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO user_ai_providers (
                user_id, slot_number, provider_type, label, encrypted_key, model, base_url, is_active, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
            ON CONFLICT (user_id, slot_number)
            DO UPDATE SET
                provider_type = EXCLUDED.provider_type,
                label = EXCLUDED.label,
                encrypted_key = EXCLUDED.encrypted_key,
                model = EXCLUDED.model,
                base_url = EXCLUDED.base_url,
                is_active = EXCLUDED.is_active,
                updated_at = NOW()
            """,
            user_id,
            slot_number,
            provider_type.lower().strip(),
            label.strip(),
            encrypted_key.strip(),
            model.strip(),
            base_url.strip() if base_url else None,
            is_active,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_user_settings(user_id)
        except Exception:
            pass

    async def delete_user_provider(self, user_id: int, slot_number: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM user_ai_providers WHERE user_id = $1 AND slot_number = $2",
            user_id,
            slot_number,
        )
        settings = await self.get_user_ai_settings(user_id)
        if settings.get("active_provider_slot") == slot_number:
            await self.set_user_active_provider_slot(user_id, None)
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_user_settings(user_id)
        except Exception:
            pass
        return "DELETE 1" in res

    async def get_user_ai_settings(self, user_id: int) -> Dict[str, Any]:
        row = await self.pool.fetchrow(
            "SELECT user_id, active_provider_slot, updated_at FROM user_ai_settings WHERE user_id = $1",
            user_id,
        )
        if not row:
            return {"user_id": user_id, "active_provider_slot": None}
        return {"user_id": row["user_id"], "active_provider_slot": row["active_provider_slot"]}

    async def set_user_active_provider_slot(self, user_id: int, slot_number: Optional[int]) -> None:
        await self.pool.execute(
            """
            INSERT INTO user_ai_settings (user_id, active_provider_slot, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id)
            DO UPDATE SET active_provider_slot = EXCLUDED.active_provider_slot, updated_at = NOW()
            """,
            user_id,
            slot_number,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.invalidate_user_settings(user_id)
        except Exception:
            pass

    # --- Multi-Provider Telemetry Tracking ---
    async def record_provider_telemetry(
        self,
        entity_type: str,
        entity_id: int,
        provider_type: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
    ) -> None:
        calc_total = total_tokens if total_tokens > 0 else (prompt_tokens + completion_tokens)
        await self.pool.execute(
            """
            INSERT INTO provider_telemetry (
                entity_type, entity_id, provider_type, model,
                prompt_tokens, completion_tokens, total_tokens, request_count,
                usage_date, last_used_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, 1, CURRENT_DATE, NOW())
            ON CONFLICT (entity_type, entity_id, provider_type, model, usage_date)
            DO UPDATE SET
                prompt_tokens = provider_telemetry.prompt_tokens + EXCLUDED.prompt_tokens,
                completion_tokens = provider_telemetry.completion_tokens + EXCLUDED.completion_tokens,
                total_tokens = provider_telemetry.total_tokens + EXCLUDED.total_tokens,
                request_count = provider_telemetry.request_count + 1,
                last_used_at = NOW()
            """,
            entity_type,
            entity_id,
            provider_type,
            model,
            prompt_tokens,
            completion_tokens,
            calc_total,
        )

    async def get_provider_telemetry(
        self,
        entity_type: str,
        entity_id: int,
        usage_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        if usage_date is None:
            rows = await self.pool.fetch(
                """
                SELECT provider_type, model, prompt_tokens, completion_tokens, total_tokens, request_count, usage_date, last_used_at
                FROM provider_telemetry
                WHERE entity_type = $1 AND entity_id = $2 AND usage_date = CURRENT_DATE
                ORDER BY total_tokens DESC
                """,
                entity_type,
                entity_id,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT provider_type, model, prompt_tokens, completion_tokens, total_tokens, request_count, usage_date, last_used_at
                FROM provider_telemetry
                WHERE entity_type = $1 AND entity_id = $2 AND usage_date = $3
                ORDER BY total_tokens DESC
                """,
                entity_type,
                entity_id,
                usage_date,
            )
        return [dict(r) for r in rows]

    # --- User Memory (Supabase) ---
    async def get_user_memory(self, user_id: int) -> str:
        row = await self.pool.fetchrow(
            "SELECT memory FROM user_memory WHERE user_id = $1",
            user_id,
        )
        return row["memory"] if row else ""

    async def set_user_memory(self, user_id: int, memory: str) -> None:
        await self.pool.execute(
            """
            INSERT INTO user_memory (user_id, memory) VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET memory = EXCLUDED.memory
            """,
            user_id,
            memory,
        )
        try:
            from utils.ai_cache import ai_cache
            ai_cache.update_cached_user_memory(user_id, memory)
        except Exception:
            pass

    # --- User About Me (Supabase) ---
    async def get_user_about_me(self, user_id: int) -> str:
        row = await self.pool.fetchrow(
            "SELECT about_me FROM user_about_me WHERE user_id = $1",
            user_id,
        )
        return row["about_me"] if row else ""

    async def set_user_about_me(self, user_id: int, about_me: str) -> None:
        await self.pool.execute(
            """
            INSERT INTO user_about_me (user_id, about_me) VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET about_me = EXCLUDED.about_me, updated_at = NOW()
            """,
            user_id,
            about_me,
        )

    # --- Token Quotas (Daily Quota Tracking via hyperparams) ---
    async def get_daily_token_usage(self, user_id: int) -> Dict[str, Any]:
        """Fetch user's daily AI token usage and remaining quota (limit set in hyperparams.py)."""
        from datetime import datetime, timezone
        import hyperparams
        max_limit = hyperparams.USER_DAILY_TOKEN_LIMIT

        today_utc = datetime.now(timezone.utc).date()
        row = await self.pool.fetchrow(
            "SELECT usage_date, tokens_used FROM user_token_usage WHERE user_id = $1",
            user_id,
        )

        tokens_used = 0
        if row and row["usage_date"] == today_utc:
            tokens_used = row["tokens_used"]

        remaining = max(0, max_limit - tokens_used)
        return {
            "tokens_used": tokens_used,
            "max_limit": max_limit,
            "remaining": remaining,
            "purchased_tokens": 0,
            "total_remaining": remaining,
            "is_premium": False,
        }

    async def add_token_usage(self, user_id: int, tokens: int) -> int:
        """Add tokens to the user's daily usage atomically and return the new daily total."""
        if tokens <= 0:
            usage = await self.get_daily_token_usage(user_id)
            return usage["tokens_used"]

        row = await self.pool.fetchrow(
            """
            INSERT INTO user_token_usage (user_id, usage_date, tokens_used, updated_at)
            VALUES ($1, CURRENT_DATE, $2, NOW())
            ON CONFLICT (user_id) DO UPDATE SET
                tokens_used = CASE
                    WHEN user_token_usage.usage_date = CURRENT_DATE THEN user_token_usage.tokens_used + $2
                    ELSE $2
                END,
                usage_date = CURRENT_DATE,
                updated_at = NOW()
            RETURNING tokens_used
            """,
            user_id,
            tokens,
        )
        return int(row["tokens_used"]) if row else 0

    async def get_guild_daily_token_usage(self, guild_id: int) -> Dict[str, Any]:
        """Fetch guild's daily AI token usage and remaining pool (limit set in hyperparams.py)."""
        from datetime import datetime, timezone
        import hyperparams
        max_limit = hyperparams.GUILD_DAILY_TOKEN_LIMIT

        today_utc = datetime.now(timezone.utc).date()
        row = await self.pool.fetchrow(
            "SELECT usage_date, tokens_used FROM guild_token_usage WHERE guild_id = $1",
            guild_id,
        )

        tokens_used = 0
        if row and row.get("usage_date") == today_utc:
            tokens_used = row.get("tokens_used", 0) or 0

        remaining = max(0, max_limit - tokens_used)
        return {
            "tokens_used": tokens_used,
            "max_limit": max_limit,
            "remaining": remaining,
            "total_remaining": remaining,
        }

    async def add_guild_token_usage(self, guild_id: int, tokens: int) -> int:
        """Add tokens to the guild's daily pool usage atomically and return the new total."""
        if tokens <= 0:
            usage = await self.get_guild_daily_token_usage(guild_id)
            return usage["tokens_used"]

        row = await self.pool.fetchrow(
            """
            INSERT INTO guild_token_usage (guild_id, usage_date, tokens_used, updated_at)
            VALUES ($1, CURRENT_DATE, $2, NOW())
            ON CONFLICT (guild_id) DO UPDATE SET
                tokens_used = CASE
                    WHEN guild_token_usage.usage_date = CURRENT_DATE THEN guild_token_usage.tokens_used + $2
                    ELSE $2
                END,
                usage_date = CURRENT_DATE,
                updated_at = NOW()
            RETURNING tokens_used
            """,
            guild_id,
            tokens,
        )
        return int(row["tokens_used"]) if row else 0


