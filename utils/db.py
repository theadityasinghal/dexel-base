from datetime import datetime, timezone, date, timedelta
from typing import Any, Dict, Optional, Tuple, List

import hyperparams
import json
import asyncpg


class DatabaseManager:
    """Async database repository for the Dexel bot using asyncpg pools (any PostgreSQL DSN)."""

    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    # --- Greetings Config ---
    async def get_greetings_config(self, guild_id: int) -> Dict[str, Any]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT join_channel_id, join_message, join_format, join_accent_color, join_ping_mode, join_auto_delete_sec,
                       leave_channel_id, leave_message, leave_format, leave_accent_color, leave_ping_mode,
                       ai_greetings_enabled, ai_theme_prompt, ai_onboarding_enabled,
                       auto_roles, delayed_auto_roles, delayed_role_delay_sec,
                       verify_gate_enabled, verify_role_id
                FROM greetings_config
                WHERE guild_id = $1
                """,
                guild_id,
            )
            if not row:
                return {
                    "join_channel_id": None,
                    "join_message": None,
                    "join_format": "basic",
                    "join_accent_color": "#5865F2",
                    "join_ping_mode": "outside",
                    "join_auto_delete_sec": 0,
                    "leave_channel_id": None,
                    "leave_message": None,
                    "leave_format": "basic",
                    "leave_accent_color": "#ED4245",
                    "leave_ping_mode": "none",
                    "ai_greetings_enabled": False,
                    "ai_theme_prompt": "",
                    "ai_onboarding_enabled": False,
                    "auto_roles": [],
                    "delayed_auto_roles": [],
                    "delayed_role_delay_sec": 0,
                    "verify_gate_enabled": False,
                    "verify_role_id": None,
                }
            
            auto_roles = json.loads(row["auto_roles"]) if isinstance(row["auto_roles"], str) else (row["auto_roles"] or [])
            delayed_roles = json.loads(row["delayed_auto_roles"]) if isinstance(row["delayed_auto_roles"], str) else (row["delayed_auto_roles"] or [])

            return {
                "join_channel_id": row["join_channel_id"],
                "join_message": row["join_message"],
                "join_format": row.get("join_format") or "basic",
                "join_accent_color": row.get("join_accent_color") or "#5865F2",
                "join_ping_mode": row.get("join_ping_mode") or "outside",
                "join_auto_delete_sec": row.get("join_auto_delete_sec") or 0,
                "leave_channel_id": row["leave_channel_id"],
                "leave_message": row["leave_message"],
                "leave_format": row.get("leave_format") or "basic",
                "leave_accent_color": row.get("leave_accent_color") or "#ED4245",
                "leave_ping_mode": row.get("leave_ping_mode") or "none",
                "ai_greetings_enabled": bool(row.get("ai_greetings_enabled")),
                "ai_theme_prompt": row.get("ai_theme_prompt") or "",
                "ai_onboarding_enabled": bool(row.get("ai_onboarding_enabled")),
                "auto_roles": auto_roles,
                "delayed_auto_roles": delayed_roles,
                "delayed_role_delay_sec": row.get("delayed_role_delay_sec") or 0,
                "verify_gate_enabled": bool(row.get("verify_gate_enabled")),
                "verify_role_id": row.get("verify_role_id"),
            }

    async def update_greetings_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of greetings configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            if key in ("auto_roles", "delayed_auto_roles") and isinstance(val, (list, tuple)):
                val = json.dumps(val)
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns)
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])
        
        query = f"""
            INSERT INTO greetings_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    async def set_join_message(self, guild_id: int, message: str) -> None:
        await self.update_greetings_config(guild_id, join_message=message)

    async def set_leave_message(self, guild_id: int, message: str) -> None:
        await self.update_greetings_config(guild_id, leave_message=message)

    async def set_join_channel(self, guild_id: int, channel_id: int) -> None:
        await self.update_greetings_config(guild_id, join_channel_id=channel_id)

    async def set_leave_channel(self, guild_id: int, channel_id: int) -> None:
        await self.update_greetings_config(guild_id, leave_channel_id=channel_id)

    # --- Counting Game ---
    async def get_counting_config(self, guild_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT current_count, last_user_id, channel_id FROM counting WHERE guild_id = $1",
            guild_id,
        )

    async def set_counting_channel(self, guild_id: int, channel_id: int) -> None:
        await self.pool.execute(
            """
            INSERT INTO counting (guild_id, channel_id, current_count, last_user_id)
            VALUES ($1, $2, 0, NULL)
            ON CONFLICT (guild_id)
            DO UPDATE SET channel_id = $2, current_count = 0, last_user_id = NULL
            """,
            guild_id,
            channel_id,
        )

    async def reset_count(self, guild_id: int) -> None:
        await self.pool.execute(
            "UPDATE counting SET current_count = 0, last_user_id = NULL WHERE guild_id = $1",
            guild_id,
        )

    async def advance_count(self, guild_id: int, user_id: int, new_count: int) -> None:
        await self.pool.execute(
            "UPDATE counting SET current_count = $2, last_user_id = $3 WHERE guild_id = $1",
            guild_id,
            new_count,
            user_id,
        )

    async def get_daily_token_usage(self, user_id: int) -> Dict[str, Any]:
        """Fetch user's daily AI token usage and remaining quota (limit set in hyperparams.py)."""
        from datetime import datetime, timezone
        max_limit = hyperparams.USER_DAILY_TOKEN_LIMIT

        today_utc = datetime.now(timezone.utc).date()
        row = await self.pool.fetchrow(
            "SELECT usage_date, tokens_used FROM user_token_usage WHERE user_id = $1",
            user_id,
        )

        tokens_used = 0
        if row and row["usage_date"] == today_utc:
            tokens_used = row["tokens_used"]

        return {
            "tokens_used": tokens_used,
            "max_limit": max_limit,
            "remaining": max(0, max_limit - tokens_used),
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
        max_limit = hyperparams.GUILD_DAILY_TOKEN_LIMIT

        today_utc = datetime.now(timezone.utc).date()
        row = await self.pool.fetchrow(
            "SELECT usage_date, tokens_used FROM guild_token_usage WHERE guild_id = $1",
            guild_id,
        )

        tokens_used = 0
        if row and row.get("usage_date") == today_utc:
            tokens_used = row.get("tokens_used", 0) or 0

        return {
            "tokens_used": tokens_used,
            "max_limit": max_limit,
            "remaining": max(0, max_limit - tokens_used),
        }

    async def add_guild_token_usage(self, guild_id: int, tokens: int) -> int:
        """Add tokens to guild's daily usage atomically and return new total."""
        if tokens <= 0:
            usage = await self.get_guild_daily_token_usage(guild_id)
            return usage["tokens_used"]

        row = await self.pool.fetchrow(
            """
            INSERT INTO guild_token_usage (guild_id, usage_date, tokens_used, updated_at)
            VALUES ($1, CURRENT_DATE, $2, NOW())
            ON CONFLICT (guild_id) DO UPDATE SET
                tokens_used = CASE
                    WHEN guild_token_usage.usage_date = CURRENT_DATE THEN guild_token_usage.tokens_used + EXCLUDED.tokens_used
                    ELSE EXCLUDED.tokens_used
                END,
                usage_date = CURRENT_DATE,
                updated_at = NOW()
            RETURNING tokens_used
            """,
            guild_id,
            tokens,
        )
        return int(row["tokens_used"]) if row else 0

    # --- AI Config & User Memory ---
    async def get_ai_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve AI configuration for a guild with safe defaults."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, pre_prompt, persona,
                   tools_web_search, tools_admin, tools_moderation, tools_external,
                   vision_enabled, audio_enabled
            FROM ai_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "channel_id": None,
                "pre_prompt": "",
                "persona": "butler",
                "tools_web_search": True,
                "tools_admin": True,
                "tools_moderation": True,
                "tools_external": True,
                "vision_enabled": True,
                "audio_enabled": True,
            }
        return {
            "channel_id": row["channel_id"],
            "pre_prompt": row["pre_prompt"] or "",
            "persona": row["persona"] or "butler",
            "tools_web_search": row["tools_web_search"] if row["tools_web_search"] is not None else True,
            "tools_admin": row["tools_admin"] if row["tools_admin"] is not None else True,
            "tools_moderation": row["tools_moderation"] if row["tools_moderation"] is not None else True,
            "tools_external": row["tools_external"] if row["tools_external"] is not None else True,
            "vision_enabled": row["vision_enabled"] if row["vision_enabled"] is not None else True,
            "audio_enabled": row["audio_enabled"] if row["audio_enabled"] is not None else True,
        }

    async def set_ai_config(
        self,
        guild_id: int,
        channel_id: Optional[int] = None,
        pre_prompt: Optional[str] = None,
        persona: Optional[str] = None,
        tools_web_search: Optional[bool] = None,
        tools_admin: Optional[bool] = None,
        tools_moderation: Optional[bool] = None,
        tools_external: Optional[bool] = None,
        vision_enabled: Optional[bool] = None,
        audio_enabled: Optional[bool] = None,
    ) -> None:
        """Upsert AI configuration for a guild."""
        current = await self.get_ai_config(guild_id)
        new_channel_id = channel_id if channel_id is not None else current["channel_id"]
        new_pre_prompt = pre_prompt if pre_prompt is not None else current["pre_prompt"]
        new_persona = persona if persona is not None else current["persona"]
        new_web = tools_web_search if tools_web_search is not None else current["tools_web_search"]
        new_admin = tools_admin if tools_admin is not None else current["tools_admin"]
        new_mod = tools_moderation if tools_moderation is not None else current["tools_moderation"]
        new_ext = tools_external if tools_external is not None else current["tools_external"]
        new_vis = vision_enabled if vision_enabled is not None else current["vision_enabled"]
        new_aud = audio_enabled if audio_enabled is not None else current["audio_enabled"]

        await self.pool.execute(
            """
            INSERT INTO ai_config (
                guild_id, channel_id, pre_prompt, persona,
                tools_web_search, tools_admin, tools_moderation, tools_external,
                vision_enabled, audio_enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (guild_id)
            DO UPDATE SET
                channel_id = EXCLUDED.channel_id,
                pre_prompt = EXCLUDED.pre_prompt,
                persona = EXCLUDED.persona,
                tools_web_search = EXCLUDED.tools_web_search,
                tools_admin = EXCLUDED.tools_admin,
                tools_moderation = EXCLUDED.tools_moderation,
                tools_external = EXCLUDED.tools_external,
                vision_enabled = EXCLUDED.vision_enabled,
                audio_enabled = EXCLUDED.audio_enabled
            """,
            guild_id,
            new_channel_id,
            new_pre_prompt,
            new_persona,
            new_web,
            new_admin,
            new_mod,
            new_ext,
            new_vis,
            new_aud,
        )

    async def unbind_ai_channel(self, guild_id: int) -> None:
        """Unbinds the designated AI channel for a guild."""
        await self.pool.execute(
            "UPDATE ai_config SET channel_id = NULL WHERE guild_id = $1",
            guild_id,
        )

    # --- Server Rules ---
    async def get_server_rules(self, guild_id: int) -> str:
        """Retrieve server rules text."""
        row = await self.pool.fetchrow(
            "SELECT rules FROM server_rules WHERE guild_id = $1",
            guild_id,
        )
        return row["rules"] if row else ""

    async def set_server_rules(self, guild_id: int, rules: str, updated_by: Optional[int] = None) -> None:
        """Save or update server rules text."""
        await self.pool.execute(
            """
            INSERT INTO server_rules (guild_id, rules, updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET rules = EXCLUDED.rules, updated_by = EXCLUDED.updated_by, updated_at = NOW()
            """,
            guild_id,
            rules,
            updated_by,
        )

    # --- Server Info ---
    async def get_server_info(self, guild_id: int) -> Optional[Dict[str, Any]]:
        row = await self.pool.fetchrow(
            "SELECT info, updated_by, updated_at FROM server_info WHERE guild_id = $1",
            guild_id,
        )
        if not row:
            return None
        return {
            "info": row["info"],
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }

    async def get_server_info_text(self, guild_id: int) -> str:
        row = await self.pool.fetchrow(
            "SELECT info FROM server_info WHERE guild_id = $1",
            guild_id,
        )
        return row["info"] if row else ""

    async def set_server_info(self, guild_id: int, info: str, updated_by: Optional[int] = None) -> None:
        await self.pool.execute(
            """
            INSERT INTO server_info (guild_id, info, updated_by, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (guild_id)
            DO UPDATE SET info = EXCLUDED.info, updated_by = EXCLUDED.updated_by, updated_at = NOW()
            """,
            guild_id,
            info,
            updated_by,
        )

    async def create_tables(self) -> None:
        """Create all database tables and indexes if they do not exist (self-migration at startup)."""
        await self.pool.execute(
            """
            CREATE TABLE IF NOT EXISTS server_rules (
                guild_id BIGINT PRIMARY KEY,
                rules TEXT NOT NULL,
                updated_by BIGINT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS ai_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                pre_prompt TEXT DEFAULT '',
                persona VARCHAR(50) DEFAULT 'butler',
                tools_web_search BOOLEAN DEFAULT TRUE,
                tools_admin BOOLEAN DEFAULT TRUE,
                tools_moderation BOOLEAN DEFAULT TRUE,
                tools_external BOOLEAN DEFAULT TRUE,
                vision_enabled BOOLEAN DEFAULT TRUE,
                audio_enabled BOOLEAN DEFAULT TRUE
            );
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS persona VARCHAR(50) DEFAULT 'butler';
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_web_search BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_admin BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_moderation BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_external BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS vision_enabled BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS audio_enabled BOOLEAN DEFAULT TRUE;

            CREATE TABLE IF NOT EXISTS server_info (
                guild_id BIGINT PRIMARY KEY,
                info TEXT NOT NULL,
                updated_by BIGINT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_token_usage (
                user_id BIGINT PRIMARY KEY,
                usage_date DATE DEFAULT CURRENT_DATE,
                tokens_used BIGINT DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS mod_logs (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                moderator_id BIGINT NOT NULL,
                action_type VARCHAR(20) NOT NULL,
                reason TEXT,
                duration_seconds INT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS temp_bans (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                unban_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS guild_activity_settings (
                guild_id BIGINT PRIMARY KEY,
                activity_window_days INT NOT NULL DEFAULT 7,
                remove_old_roles BOOLEAN NOT NULL DEFAULT FALSE
            );

            CREATE TABLE IF NOT EXISTS user_activity_raw (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT,
                source VARCHAR(20) NOT NULL,
                timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_activity_hourly (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                hour TIMESTAMPTZ NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, hour, source)
            );

            CREATE TABLE IF NOT EXISTS user_activity_daily (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                day DATE NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, day, source)
            );

            CREATE TABLE IF NOT EXISTS user_activity_monthly (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                month DATE NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, month, source)
            );

            CREATE TABLE IF NOT EXISTS activity_role_tiers (
                guild_id BIGINT NOT NULL,
                role_id BIGINT NOT NULL,
                required_points INT NOT NULL,
                PRIMARY KEY (guild_id, role_id)
            );

            CREATE TABLE IF NOT EXISTS activity_blacklists (
                guild_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                blacklist_type VARCHAR(20) NOT NULL,
                PRIMARY KEY (guild_id, target_id, blacklist_type)
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id BIGINT PRIMARY KEY,
                activity_notifications BOOLEAN NOT NULL DEFAULT TRUE
            );

            CREATE TABLE IF NOT EXISTS activity_multipliers (
                guild_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                multiplier_type VARCHAR(20) NOT NULL,
                multiplier DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                PRIMARY KEY (guild_id, target_id, multiplier_type)
            );

            CREATE TABLE IF NOT EXISTS giveaways (
                giveaway_id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL DEFAULT 0,
                host_id BIGINT NOT NULL,
                prize TEXT NOT NULL,
                winner_count INT NOT NULL DEFAULT 1,
                ends_at TIMESTAMPTZ NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                max_participants INT,
                min_points INT DEFAULT 0,
                required_role_id BIGINT,
                min_account_age INT DEFAULT 0,
                min_server_age INT DEFAULT 0,
                ticket_multipliers JSONB DEFAULT '{}'::jsonb,
                custom_rules JSONB DEFAULT '[]'::jsonb,
                claim_info TEXT,
                winners JSONB DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS giveaway_entries (
                giveaway_id BIGINT REFERENCES giveaways(giveaway_id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                ticket_count INT NOT NULL DEFAULT 1,
                entered_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (giveaway_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS user_command_stats (
                user_id BIGINT PRIMARY KEY,
                total_commands BIGINT DEFAULT 1,
                first_seen_at TIMESTAMPTZ DEFAULT NOW(),
                last_command_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE user_command_stats ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ DEFAULT NOW();
            ALTER TABLE user_command_stats ADD COLUMN IF NOT EXISTS last_command_at TIMESTAMPTZ DEFAULT NOW();

            CREATE TABLE IF NOT EXISTS global_bot_stats (
                stat_key VARCHAR(50) PRIMARY KEY,
                count_value BIGINT DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS ticket_configs (
                guild_id BIGINT PRIMARY KEY,
                category_id BIGINT NOT NULL,
                staff_role_id BIGINT NOT NULL,
                embed_title TEXT NOT NULL,
                embed_description TEXT NOT NULL,
                embed_color INT DEFAULT 3447003,
                ai_enabled BOOLEAN DEFAULT TRUE,
                ai_system_prompt TEXT DEFAULT '',
                auto_close_seconds INT DEFAULT 300,
                log_channel_id BIGINT NOT NULL,
                panel_channel_id BIGINT,
                panel_message_id BIGINT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS tickets (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT UNIQUE NOT NULL,
                user_id BIGINT NOT NULL,
                status VARCHAR(20) DEFAULT 'open',
                ai_active BOOLEAN DEFAULT TRUE,
                last_message_by VARCHAR(10) DEFAULT 'user',
                last_ai_message_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                closed_at TIMESTAMPTZ,
                closed_by_id BIGINT
            );

            CREATE TABLE IF NOT EXISTS ticket_faqs (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                embedding JSONB,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_ticket_faqs_guild ON ticket_faqs(guild_id);

            CREATE TABLE IF NOT EXISTS greetings_config (
                guild_id BIGINT PRIMARY KEY,
                join_channel_id BIGINT,
                join_message TEXT,
                join_format VARCHAR(20) DEFAULT 'basic',
                join_accent_color VARCHAR(10) DEFAULT '#5865F2',
                join_ping_mode VARCHAR(20) DEFAULT 'outside',
                join_auto_delete_sec INT DEFAULT 0,
                leave_channel_id BIGINT,
                leave_message TEXT,
                leave_format VARCHAR(20) DEFAULT 'basic',
                leave_accent_color VARCHAR(10) DEFAULT '#ED4245',
                leave_ping_mode VARCHAR(20) DEFAULT 'none',
                ai_greetings_enabled BOOLEAN DEFAULT FALSE,
                ai_theme_prompt TEXT DEFAULT '',
                ai_onboarding_enabled BOOLEAN DEFAULT FALSE,
                auto_roles JSONB DEFAULT '[]'::jsonb,
                delayed_auto_roles JSONB DEFAULT '[]'::jsonb,
                delayed_role_delay_sec INT DEFAULT 0,
                verify_gate_enabled BOOLEAN DEFAULT FALSE,
                verify_role_id BIGINT
            );

            CREATE TABLE IF NOT EXISTS guild_token_usage (
                guild_id BIGINT PRIMARY KEY,
                usage_date DATE DEFAULT CURRENT_DATE,
                tokens_used BIGINT DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_format VARCHAR(20) DEFAULT 'basic';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_accent_color VARCHAR(10) DEFAULT '#5865F2';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_ping_mode VARCHAR(20) DEFAULT 'outside';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_auto_delete_sec INT DEFAULT 0;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_format VARCHAR(20) DEFAULT 'basic';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_accent_color VARCHAR(10) DEFAULT '#ED4245';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_ping_mode VARCHAR(20) DEFAULT 'none';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS ai_greetings_enabled BOOLEAN DEFAULT FALSE;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS ai_theme_prompt TEXT DEFAULT '';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS ai_onboarding_enabled BOOLEAN DEFAULT FALSE;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS auto_roles JSONB DEFAULT '[]'::jsonb;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS delayed_auto_roles JSONB DEFAULT '[]'::jsonb;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS delayed_role_delay_sec INT DEFAULT 0;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS verify_gate_enabled BOOLEAN DEFAULT FALSE;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS verify_role_id BIGINT;

            CREATE TABLE IF NOT EXISTS autolog_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                log_bans BOOLEAN NOT NULL DEFAULT TRUE,
                log_kicks BOOLEAN NOT NULL DEFAULT TRUE,
                log_timeouts BOOLEAN NOT NULL DEFAULT TRUE,
                log_unbans BOOLEAN NOT NULL DEFAULT TRUE,
                log_slowmode BOOLEAN NOT NULL DEFAULT TRUE,
                log_member_joins BOOLEAN NOT NULL DEFAULT TRUE,
                log_member_leaves BOOLEAN NOT NULL DEFAULT TRUE,
                log_member_role_changes BOOLEAN NOT NULL DEFAULT TRUE,
                log_member_nick_changes BOOLEAN NOT NULL DEFAULT TRUE,
                log_message_deletes BOOLEAN NOT NULL DEFAULT TRUE,
                log_message_edits BOOLEAN NOT NULL DEFAULT TRUE,
                log_bulk_deletes BOOLEAN NOT NULL DEFAULT TRUE,
                log_channel_updates BOOLEAN NOT NULL DEFAULT TRUE,
                log_role_updates BOOLEAN NOT NULL DEFAULT TRUE,
                log_server_updates BOOLEAN NOT NULL DEFAULT TRUE,
                log_invite_events BOOLEAN NOT NULL DEFAULT TRUE,
                log_voice_events BOOLEAN NOT NULL DEFAULT TRUE,
                log_automod BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS autolog_events_daily (
                guild_id BIGINT NOT NULL,
                event_category VARCHAR(30) NOT NULL,
                event_type VARCHAR(30) NOT NULL,
                day DATE NOT NULL DEFAULT CURRENT_DATE,
                count INT NOT NULL DEFAULT 1,
                PRIMARY KEY (guild_id, event_type, day)
            );


            ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS activity_notifications BOOLEAN NOT NULL DEFAULT TRUE;


            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS blocked_role_id BIGINT;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS giveaway_type VARCHAR(30) NOT NULL DEFAULT 'standard';
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS split_steal_data JSONB DEFAULT '{}'::jsonb;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS decision_deadline TIMESTAMPTZ;

            CREATE TABLE IF NOT EXISTS user_timezones (
                user_id BIGINT PRIMARY KEY,
                timezone VARCHAR(50) NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS reminders (
                reminder_id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                guild_id BIGINT,
                channel_id BIGINT,
                message TEXT NOT NULL,
                ends_at TIMESTAMPTZ NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                recurrence VARCHAR(50),
                category VARCHAR(30) DEFAULT 'general',
                status VARCHAR(20) DEFAULT 'active'
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_ends_at ON reminders(ends_at) WHERE status = 'active';
            CREATE INDEX IF NOT EXISTS idx_reminders_user_id ON reminders(user_id);

            CREATE TABLE IF NOT EXISTS guild_transcribe_settings (
                guild_id BIGINT PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS invite_config (
                guild_id BIGINT PRIMARY KEY,
                enabled BOOLEAN NOT NULL DEFAULT TRUE,
                fake_threshold_days INT NOT NULL DEFAULT 3,
                dont_count_rejoins BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS invite_roles (
                guild_id BIGINT NOT NULL,
                role_id BIGINT NOT NULL,
                threshold INT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (guild_id, role_id)
            );
            CREATE INDEX IF NOT EXISTS idx_invite_roles_guild ON invite_roles(guild_id, threshold ASC);

            CREATE TABLE IF NOT EXISTS member_invites (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                regular INT NOT NULL DEFAULT 0,
                leaves INT NOT NULL DEFAULT 0,
                fakes INT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (guild_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_member_invites_guild ON member_invites(guild_id);

            CREATE TABLE IF NOT EXISTS invite_joins_ledger (
                id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                joined_user_id BIGINT NOT NULL,
                inviter_id BIGINT,
                invite_code VARCHAR(64),
                source_type VARCHAR(32) NOT NULL DEFAULT 'invite',
                is_fake BOOLEAN NOT NULL DEFAULT FALSE,
                fake_reason VARCHAR(64),
                is_rejoin BOOLEAN NOT NULL DEFAULT FALSE,
                is_left BOOLEAN NOT NULL DEFAULT FALSE,
                joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                left_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS idx_invite_ledger_guild_user ON invite_joins_ledger(guild_id, joined_user_id, joined_at DESC);
            CREATE INDEX IF NOT EXISTS idx_invite_ledger_inviter ON invite_joins_ledger(guild_id, inviter_id, joined_at DESC);

            CREATE TABLE IF NOT EXISTS guild_member_count_history (
                id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                member_count INT NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_guild_member_history_time ON guild_member_count_history(guild_id, recorded_at ASC);

            CREATE TABLE IF NOT EXISTS bot_blacklists (
                target_id BIGINT NOT NULL,
                target_type VARCHAR(10) NOT NULL,
                reason TEXT DEFAULT 'Violation of bot rules / abuse',
                created_at TIMESTAMPTZ DEFAULT NOW(),
                created_by BIGINT NOT NULL,
                PRIMARY KEY (target_id, target_type)
            );
            CREATE INDEX IF NOT EXISTS idx_bot_blacklists_type ON bot_blacklists(target_type);

            CREATE TABLE IF NOT EXISTS feed_subscriptions (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                feed_type VARCHAR(32) NOT NULL DEFAULT 'reddit',
                source_id VARCHAR(128) NOT NULL,
                ping_role_id BIGINT DEFAULT NULL,
                custom_message TEXT DEFAULT NULL,
                flair_filter TEXT DEFAULT NULL,
                use_webhook BOOLEAN DEFAULT FALSE,
                total_posts_delivered INT DEFAULT 0,
                enabled BOOLEAN DEFAULT TRUE,
                last_error TEXT DEFAULT NULL,
                consecutive_errors INT DEFAULT 0,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE feed_subscriptions ADD COLUMN IF NOT EXISTS use_webhook BOOLEAN DEFAULT FALSE;
            ALTER TABLE feed_subscriptions ADD COLUMN IF NOT EXISTS total_posts_delivered INT DEFAULT 0;
            CREATE INDEX IF NOT EXISTS idx_feed_subs_guild ON feed_subscriptions(guild_id);
            CREATE INDEX IF NOT EXISTS idx_feed_subs_active ON feed_subscriptions(feed_type, source_id) WHERE enabled = TRUE;

            CREATE TABLE IF NOT EXISTS feed_seen_posts (
                feed_id INT REFERENCES feed_subscriptions(id) ON DELETE CASCADE,
                post_id VARCHAR(128) NOT NULL,
                seen_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (feed_id, post_id)
            );
            ALTER TABLE feed_seen_posts ALTER COLUMN post_id TYPE VARCHAR(128);
            CREATE INDEX IF NOT EXISTS idx_feed_seen_posts_time ON feed_seen_posts(seen_at);


            CREATE TABLE IF NOT EXISTS dehoist_config (
                guild_id BIGINT PRIMARY KEY,
                auto_dehoist_enabled BOOLEAN DEFAULT FALSE,
                action_mode TEXT DEFAULT 'strip',
                fallback_name TEXT DEFAULT 'Dehoisted {username}',
                custom_hoist_chars TEXT DEFAULT '',
                exempt_roles JSONB DEFAULT '[]'::jsonb,
                ignore_bots BOOLEAN DEFAULT TRUE,
                log_actions BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS starboard_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                star_emoji TEXT DEFAULT '⭐',
                threshold INT DEFAULT 3,
                ignore_channels JSONB DEFAULT '[]'::jsonb,
                allow_self_star BOOLEAN DEFAULT TRUE,
                allow_bots BOOLEAN DEFAULT FALSE,
                enabled BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS starboard_messages (
                message_id BIGINT PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                author_id BIGINT NOT NULL,
                starboard_channel_id BIGINT,
                starboard_message_id BIGINT,
                star_count INT DEFAULT 0,
                starred_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_starboard_messages_guild_author ON starboard_messages(guild_id, author_id);

            CREATE TABLE IF NOT EXISTS user_memory (
                user_id BIGINT PRIMARY KEY,
                memory TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_about_me (
                user_id BIGINT PRIMARY KEY,
                about_me TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            """
        )

    # --- User Memory ---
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

    # --- User About Me ---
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

    # --- Moderation Logs & Tempbans ---
    async def add_mod_log(
        self,
        guild_id: int,
        target_id: int,
        moderator_id: int,
        action_type: str,
        reason: Optional[str] = None,
        duration_seconds: Optional[int] = None,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO mod_logs (guild_id, target_id, moderator_id, action_type, reason, duration_seconds)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            guild_id,
            target_id,
            moderator_id,
            action_type,
            reason,
            duration_seconds,
        )

    async def get_mod_logs(
        self,
        guild_id: int,
        target_id: Optional[int] = None,
        limit: int = 15,
    ) -> list[asyncpg.Record]:
        if target_id is not None:
            return await self.pool.fetch(
                """
                SELECT id, target_id, moderator_id, action_type, reason, duration_seconds, created_at
                FROM mod_logs
                WHERE guild_id = $1 AND target_id = $2
                ORDER BY created_at DESC
                LIMIT $3
                """,
                guild_id,
                target_id,
                limit,
            )
        else:
            return await self.pool.fetch(
                """
                SELECT id, target_id, moderator_id, action_type, reason, duration_seconds, created_at
                FROM mod_logs
                WHERE guild_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                guild_id,
                limit,
            )

    async def add_temp_ban(self, guild_id: int, user_id: int, unban_at: Any) -> None:
        await self.pool.execute(
            """
            INSERT INTO temp_bans (guild_id, user_id, unban_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, user_id) DO UPDATE SET unban_at = EXCLUDED.unban_at
            """,
            guild_id,
            user_id,
            unban_at,
        )

    async def remove_temp_ban(self, guild_id: int, user_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM temp_bans WHERE guild_id = $1 AND user_id = $2",
            guild_id,
            user_id,
        )

    async def get_expired_temp_bans(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT guild_id, user_id FROM temp_bans WHERE unban_at <= NOW()"
        )

    # --- Activity Tracking ---
    async def set_activity_window_days(self, guild_id: int, days: int) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, activity_window_days)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET activity_window_days = EXCLUDED.activity_window_days
            """,
            guild_id,
            days,
        )

    async def set_remove_old_roles(self, guild_id: int, remove: bool) -> None:
        await self.pool.execute(
            """
            INSERT INTO guild_activity_settings (guild_id, remove_old_roles)
            VALUES ($1, $2)
            ON CONFLICT (guild_id) DO UPDATE SET remove_old_roles = EXCLUDED.remove_old_roles
            """,
            guild_id,
            remove,
        )

    async def add_activity_role_tier(self, guild_id: int, role_id: int, points: int) -> None:
        await self.pool.execute(
            """
            INSERT INTO activity_role_tiers (guild_id, role_id, required_points)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id) DO UPDATE SET required_points = EXCLUDED.required_points
            """,
            guild_id,
            role_id,
            points,
        )

    async def remove_activity_role_tier(self, guild_id: int, role_id: int) -> None:
        await self.pool.execute(
            "DELETE FROM activity_role_tiers WHERE guild_id = $1 AND role_id = $2",
            guild_id,
            role_id,
        )

    async def add_activity_blacklist(self, guild_id: int, target_id: int, blacklist_type: str) -> None:
        await self.pool.execute(
            """
            INSERT INTO activity_blacklists (guild_id, target_id, blacklist_type)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, target_id, blacklist_type) DO NOTHING
            """,
            guild_id,
            target_id,
            blacklist_type,
        )

    async def remove_activity_blacklist(self, guild_id: int, target_id: int, blacklist_type: str) -> None:
        await self.pool.execute(
            "DELETE FROM activity_blacklists WHERE guild_id = $1 AND target_id = $2 AND blacklist_type = $3",
            guild_id,
            target_id,
            blacklist_type,
        )

    async def flush_activity_data(
        self,
        raw_records: list[tuple[int, int, Optional[int], str, Any]],
        hourly_counts: list[tuple[int, int, str, Any, float]],
        daily_counts: list[tuple[int, int, str, Any, float]],
        monthly_counts: list[tuple[int, int, str, Any, float]],
    ) -> None:
        """Batch insert raw points and update rollup counts in database."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if raw_records:
                    await conn.executemany(
                        """
                        INSERT INTO user_activity_raw (user_id, guild_id, channel_id, source, timestamp)
                        VALUES ($1, $2, $3, $4, $5)
                        """,
                        raw_records,
                    )
                if hourly_counts:
                    await conn.executemany(
                        """
                        INSERT INTO user_activity_hourly (guild_id, user_id, source, hour, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, hour, source)
                        DO UPDATE SET points = user_activity_hourly.points + EXCLUDED.points
                        """,
                        hourly_counts,
                    )
                if daily_counts:
                    await conn.executemany(
                        """
                        INSERT INTO user_activity_daily (guild_id, user_id, source, day, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, day, source)
                        DO UPDATE SET points = user_activity_daily.points + EXCLUDED.points
                        """,
                        daily_counts,
                    )
                if monthly_counts:
                    await conn.executemany(
                        """
                        INSERT INTO user_activity_monthly (guild_id, user_id, source, month, points)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (guild_id, user_id, month, source)
                        DO UPDATE SET points = user_activity_monthly.points + EXCLUDED.points
                        """,
                        monthly_counts,
                    )

    async def load_activity_hourly_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, hour, points
            FROM user_activity_hourly
            WHERE hour >= NOW() - INTERVAL '90 days'
            """
        )

    async def load_activity_daily_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT guild_id, user_id, source, day, points
            FROM user_activity_daily
            WHERE day >= CURRENT_DATE - INTERVAL '720 days'
            """
        )

    async def load_activity_monthly_rollups(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT guild_id, user_id, source, month, points FROM user_activity_monthly"
        )

    async def load_all_guild_activity_settings(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, activity_window_days, remove_old_roles FROM guild_activity_settings")

    async def get_guild_activity_settings(self, guild_id: int) -> Dict[str, Any]:
        row = await self.pool.fetchrow(
            "SELECT activity_window_days, remove_old_roles FROM guild_activity_settings WHERE guild_id = $1",
            guild_id,
        )
        if not row:
            return {"activity_window_days": 7, "remove_old_roles": False}
        return {
            "activity_window_days": row["activity_window_days"] or 7,
            "remove_old_roles": bool(row["remove_old_roles"]),
        }

    async def load_all_activity_role_tiers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, role_id, required_points FROM activity_role_tiers")

    async def get_guild_activity_role_tiers(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT role_id, required_points FROM activity_role_tiers WHERE guild_id = $1 ORDER BY required_points ASC",
            guild_id,
        )

    async def load_all_activity_blacklists(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, blacklist_type FROM activity_blacklists")

    # --- User Settings & Activity Multipliers ---
    async def get_user_notification_settings(self, user_id: int) -> Dict[str, bool]:
        """Fetch all notification toggles for a user with default True values."""
        row = await self.pool.fetchrow(
            "SELECT activity_notifications FROM user_settings WHERE user_id = $1",
            user_id,
        )
        if not row:
            return {"activity_notifications": True}
        act = row["activity_notifications"] if row["activity_notifications"] is not None else True
        return {"activity_notifications": bool(act)}

    async def get_user_notification_setting(self, user_id: int) -> bool:
        """Fetch activity notification toggle (backwards compatible)."""
        row = await self.pool.fetchrow(
            "SELECT activity_notifications FROM user_settings WHERE user_id = $1",
            user_id,
        )
        return bool(row["activity_notifications"]) if row and row["activity_notifications"] is not None else True

    async def set_user_notification_setting(self, user_id: int, enabled: bool) -> None:
        """Update activity notification toggle."""
        await self.pool.execute(
            """
            INSERT INTO user_settings (user_id, activity_notifications)
            VALUES ($1, $2)
            ON CONFLICT (user_id) DO UPDATE SET activity_notifications = EXCLUDED.activity_notifications
            """,
            user_id,
            enabled,
        )

    async def add_activity_multiplier(self, guild_id: int, target_id: int, mult_type: str, multiplier: float) -> None:
        await self.pool.execute(
            """
            INSERT INTO activity_multipliers (guild_id, target_id, multiplier_type, multiplier)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, target_id, multiplier_type) DO UPDATE SET multiplier = EXCLUDED.multiplier
            """,
            guild_id,
            target_id,
            mult_type,
            multiplier,
        )

    async def remove_activity_multiplier(self, guild_id: int, target_id: int, mult_type: str) -> None:
        await self.pool.execute(
            "DELETE FROM activity_multipliers WHERE guild_id = $1 AND target_id = $2 AND multiplier_type = $3",
            guild_id,
            target_id,
            mult_type,
        )

    async def load_all_activity_multipliers(self) -> list[asyncpg.Record]:
        return await self.pool.fetch("SELECT guild_id, target_id, multiplier_type, multiplier FROM activity_multipliers")

    # --- Giveaway Repository Methods ---
    async def create_giveaway(
        self,
        guild_id: int,
        channel_id: int,
        host_id: int,
        prize: str,
        winner_count: int,
        ends_at: Any,
        max_participants: Optional[int] = None,
        min_points: int = 0,
        required_role_id: Optional[int] = None,
        blocked_role_id: Optional[int] = None,
        min_account_age: int = 0,
        min_server_age: int = 0,
        ticket_multipliers: Optional[Dict[str, int]] = None,
        custom_rules: Optional[List[str]] = None,
        claim_info: Optional[str] = None,
        giveaway_type: str = "standard",
        decision_deadline: Optional[datetime] = None,
    ) -> int:
        mult_json = json.dumps(ticket_multipliers or {})
        rules_json = json.dumps(custom_rules or [])
        row = await self.pool.fetchrow(
            """
            INSERT INTO giveaways (
                guild_id, channel_id, host_id, prize, winner_count, ends_at,
                max_participants, min_points, required_role_id, blocked_role_id,
                min_account_age, min_server_age, ticket_multipliers, custom_rules, claim_info,
                giveaway_type, decision_deadline
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb, $14::jsonb, $15, $16, $17)
            RETURNING giveaway_id
            """,
            guild_id,
            channel_id,
            host_id,
            prize,
            winner_count,
            ends_at,
            max_participants,
            min_points,
            required_role_id,
            blocked_role_id,
            min_account_age,
            min_server_age,
            mult_json,
            rules_json,
            claim_info,
            giveaway_type,
            decision_deadline,
        )
        return row["giveaway_id"]

    async def update_giveaway_message_id(self, giveaway_id: int, message_id: int) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET message_id = $2 WHERE giveaway_id = $1",
            giveaway_id,
            message_id,
        )

    async def edit_giveaway(
        self,
        giveaway_id: int,
        prize: Optional[str] = None,
        winner_count: Optional[int] = None,
        ends_at: Optional[datetime] = None,
        max_participants: Optional[int] = None,
        claim_info: Optional[str] = None,
        clear_max_participants: bool = False,
    ) -> None:
        updates = []
        params = [giveaway_id]

        if prize is not None:
            params.append(prize)
            updates.append(f"prize = ${len(params)}")
        if winner_count is not None:
            params.append(winner_count)
            updates.append(f"winner_count = ${len(params)}")
        if ends_at is not None:
            params.append(ends_at)
            updates.append(f"ends_at = ${len(params)}")
        if clear_max_participants:
            updates.append("max_participants = NULL")
        elif max_participants is not None:
            params.append(max_participants)
            updates.append(f"max_participants = ${len(params)}")
        if claim_info is not None:
            params.append(claim_info)
            updates.append(f"claim_info = ${len(params)}")

        if updates:
            query = f"UPDATE giveaways SET {', '.join(updates)} WHERE giveaway_id = $1"
            await self.pool.execute(query, *params)

    async def pause_giveaway(self, giveaway_id: int, paused_at: datetime) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET status = 'paused', paused_at = $2 WHERE giveaway_id = $1",
            giveaway_id,
            paused_at,
        )

    async def resume_giveaway(self, giveaway_id: int, new_ends_at: datetime) -> None:
        await self.pool.execute(
            "UPDATE giveaways SET status = 'active', ends_at = $2, paused_at = NULL WHERE giveaway_id = $1",
            giveaway_id,
            new_ends_at,
        )

    async def get_giveaway(self, giveaway_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT * FROM giveaways WHERE giveaway_id = $1",
            giveaway_id,
        )

    async def get_giveaway_by_message(self, message_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT * FROM giveaways WHERE message_id = $1",
            message_id,
        )

    async def get_active_giveaways(self, guild_id: Optional[int] = None, include_paused: bool = False) -> list[asyncpg.Record]:
        statuses = "('active', 'paused')" if include_paused else "('active')"
        if guild_id:
            return await self.pool.fetch(
                f"SELECT * FROM giveaways WHERE guild_id = $1 AND status IN {statuses} ORDER BY ends_at ASC",
                guild_id,
            )
        return await self.pool.fetch(
            f"SELECT * FROM giveaways WHERE status IN {statuses} ORDER BY ends_at ASC"
        )

    async def end_giveaway(self, giveaway_id: int, status: str, winners: list[int]) -> None:
        winners_json = json.dumps(winners)
        await self.pool.execute(
            "UPDATE giveaways SET status = $2, winners = $3::jsonb WHERE giveaway_id = $1",
            giveaway_id,
            status,
            winners_json,
        )

    async def set_giveaway_decision_pending(
        self,
        giveaway_id: int,
        finalists: list[int],
        decision_deadline: datetime,
    ) -> None:
        winners_json = json.dumps(finalists)
        await self.pool.execute(
            """
            UPDATE giveaways
            SET status = 'decision_pending',
                winners = $2::jsonb,
                decision_deadline = $3,
                split_steal_data = '{}'::jsonb
            WHERE giveaway_id = $1
            """,
            giveaway_id,
            winners_json,
            decision_deadline,
        )

    async def update_split_steal_decision(self, giveaway_id: int, user_id: int, decision: str) -> Optional[dict]:
        gaw = await self.get_giveaway(giveaway_id)
        if not gaw:
            return None
        data = gaw.get("split_steal_data") or {}
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except Exception:
                data = {}
        data[str(user_id)] = decision
        await self.pool.execute(
            "UPDATE giveaways SET split_steal_data = $2::jsonb WHERE giveaway_id = $1",
            giveaway_id,
            json.dumps(data),
        )
        return data

    async def get_pending_decision_giveaways(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT * FROM giveaways WHERE status = 'decision_pending' ORDER BY decision_deadline ASC"
        )

    async def add_giveaway_entry(self, giveaway_id: int, user_id: int, ticket_count: int = 1) -> None:
        await self.pool.execute(
            """
            INSERT INTO giveaway_entries (giveaway_id, user_id, ticket_count)
            VALUES ($1, $2, $3)
            ON CONFLICT (giveaway_id, user_id)
            DO UPDATE SET ticket_count = EXCLUDED.ticket_count
            """,
            giveaway_id,
            user_id,
            ticket_count,
        )

    async def remove_giveaway_entry(self, giveaway_id: int, user_id: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
            giveaway_id,
            user_id,
        )
        return res != "DELETE 0"

    async def get_giveaway_entries(self, giveaway_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 ORDER BY entered_at ASC",
            giveaway_id,
        )

    async def get_user_giveaway_entry(self, giveaway_id: int, user_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT user_id, ticket_count, entered_at FROM giveaway_entries WHERE giveaway_id = $1 AND user_id = $2",
            giveaway_id,
            user_id,
        )

    async def get_giveaway_entry_count(self, giveaway_id: int) -> int:
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM giveaway_entries WHERE giveaway_id = $1",
            giveaway_id,
        )
        return row["cnt"] if row else 0

    # --- Command Usage Statistics & Daily Active Users (DAU) ---
    async def increment_command_stats(self, user_id: int) -> Tuple[int, int]:
        """Increment user and global command count atomically, returning (user_total, global_total)."""
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                user_row = await conn.fetchrow(
                    """
                    INSERT INTO user_command_stats (user_id, total_commands, first_seen_at, last_command_at)
                    VALUES ($1, 1, NOW(), NOW())
                    ON CONFLICT (user_id)
                    DO UPDATE SET total_commands = user_command_stats.total_commands + 1, last_command_at = NOW()
                    RETURNING total_commands;
                    """,
                    user_id,
                )
                user_total = user_row["total_commands"] if user_row else 1

                global_row = await conn.fetchrow(
                    """
                    INSERT INTO global_bot_stats (stat_key, count_value)
                    VALUES ('total_commands', 1)
                    ON CONFLICT (stat_key)
                    DO UPDATE SET count_value = global_bot_stats.count_value + 1
                    RETURNING count_value;
                    """
                )
                global_total = global_row["count_value"] if global_row else 1

                return user_total, global_total

    async def get_user_command_stats(self, user_id: int) -> int:
        """Fetch total commands executed by a given user."""
        row = await self.pool.fetchrow(
            "SELECT total_commands FROM user_command_stats WHERE user_id = $1",
            user_id,
        )
        return row["total_commands"] if row else 0

    async def get_global_command_stats(self) -> int:
        """Fetch total commands executed globally across all users."""
        row = await self.pool.fetchrow(
            "SELECT count_value FROM global_bot_stats WHERE stat_key = 'total_commands'"
        )
        return row["count_value"] if row else 0

    # --- Ticketing System ---
    async def get_ticket_config(self, guild_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow(
            "SELECT * FROM ticket_configs WHERE guild_id = $1",
            guild_id,
        )

    async def set_ticket_config(
        self,
        guild_id: int,
        category_id: int,
        staff_role_id: int,
        embed_title: str,
        embed_description: str,
        log_channel_id: int,
        ai_enabled: bool = True,
        ai_system_prompt: str = "",
        auto_close_seconds: int = hyperparams.TICKET_DEFAULT_AUTO_CLOSE_SECONDS,
        embed_color: int = 3447003,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO ticket_configs (
                guild_id, category_id, staff_role_id, embed_title, embed_description,
                log_channel_id, ai_enabled, ai_system_prompt, auto_close_seconds, embed_color
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (guild_id) DO UPDATE SET
                category_id = EXCLUDED.category_id,
                staff_role_id = EXCLUDED.staff_role_id,
                embed_title = EXCLUDED.embed_title,
                embed_description = EXCLUDED.embed_description,
                log_channel_id = EXCLUDED.log_channel_id,
                ai_enabled = EXCLUDED.ai_enabled,
                ai_system_prompt = EXCLUDED.ai_system_prompt,
                auto_close_seconds = EXCLUDED.auto_close_seconds,
                embed_color = EXCLUDED.embed_color
            """,
            guild_id,
            category_id,
            staff_role_id,
            embed_title,
            embed_description,
            log_channel_id,
            ai_enabled,
            ai_system_prompt,
            auto_close_seconds,
            embed_color,
        )

    async def update_ticket_panel(self, guild_id: int, panel_channel_id: int, panel_message_id: int) -> None:
        await self.pool.execute(
            """
            UPDATE ticket_configs
            SET panel_channel_id = $2, panel_message_id = $3
            WHERE guild_id = $1
            """,
            guild_id,
            panel_channel_id,
            panel_message_id,
        )

    async def delete_ticket_config(self, guild_id: int) -> None:
        await self.pool.execute("DELETE FROM ticket_configs WHERE guild_id = $1", guild_id)

    async def create_ticket(self, guild_id: int, channel_id: int, user_id: int, ai_active: bool) -> asyncpg.Record:
        return await self.pool.fetchrow(
            """
            INSERT INTO tickets (guild_id, channel_id, user_id, status, ai_active, last_message_by, created_at)
            VALUES ($1, $2, $3, 'open', $4, 'user', NOW())
            RETURNING *
            """,
            guild_id,
            channel_id,
            user_id,
            ai_active,
        )

    async def get_open_user_tickets_count(self, guild_id: int, user_id: int) -> int:
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM tickets WHERE guild_id = $1 AND user_id = $2 AND status = 'open'",
            guild_id,
            user_id,
        )
        return row["cnt"] if row else 0

    async def get_ticket_by_channel(self, channel_id: int) -> Optional[asyncpg.Record]:
        return await self.pool.fetchrow("SELECT * FROM tickets WHERE channel_id = $1", channel_id)

    async def update_ticket_ai_state(
        self,
        channel_id: int,
        ai_active: bool,
        last_message_by: str,
        update_ai_time: bool = False,
    ) -> None:
        if update_ai_time:
            await self.pool.execute(
                """
                UPDATE tickets
                SET ai_active = $2, last_message_by = $3, last_ai_message_at = NOW()
                WHERE channel_id = $1
                """,
                channel_id,
                ai_active,
                last_message_by,
            )
        else:
            await self.pool.execute(
                """
                UPDATE tickets
                SET ai_active = $2, last_message_by = $3
                WHERE channel_id = $1
                """,
                channel_id,
                ai_active,
                last_message_by,
            )

    async def close_ticket_db(self, channel_id: int, closed_by_id: int) -> None:
        await self.pool.execute(
            """
            UPDATE tickets
            SET status = 'closed', closed_at = NOW(), closed_by_id = $2, ai_active = FALSE
            WHERE channel_id = $1
            """,
            channel_id,
            closed_by_id,
        )

    async def delete_ticket_db(self, channel_id: int) -> None:
        await self.pool.execute("DELETE FROM tickets WHERE channel_id = $1", channel_id)

    async def get_inactive_ai_tickets(self) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            """
            SELECT t.channel_id, t.guild_id, t.user_id, tc.auto_close_seconds,
                   EXTRACT(EPOCH FROM (NOW() - t.last_ai_message_at)) as elapsed_seconds
            FROM tickets t
            JOIN ticket_configs tc ON t.guild_id = tc.guild_id
            WHERE t.status = 'open'
              AND t.ai_active = TRUE
              AND t.last_message_by = 'ai'
              AND t.last_ai_message_at IS NOT NULL
              AND NOW() - t.last_ai_message_at >= (0.7 * tc.auto_close_seconds || ' seconds')::INTERVAL
            """
        )

    # --- Ticket FAQ Knowledge Base (RAG) ---
    async def get_ticket_faqs(self, guild_id: int) -> list[asyncpg.Record]:
        return await self.pool.fetch(
            "SELECT id, guild_id, question, answer, embedding, created_at FROM ticket_faqs WHERE guild_id = $1 ORDER BY id ASC",
            guild_id,
        )

    async def add_ticket_faq(
        self,
        guild_id: int,
        question: str,
        answer: str,
        embedding: Optional[List[float]] = None,
    ) -> Tuple[bool, str]:
        """Adds an FAQ up to a maximum of 10 per guild."""
        count_row = await self.pool.fetchrow(
            "SELECT COUNT(*) as cnt FROM ticket_faqs WHERE guild_id = $1",
            guild_id,
        )
        if count_row and count_row["cnt"] >= 10:
            return False, "Maximum limit of 10 FAQs reached for this server."

        emb_json = json.dumps(embedding) if embedding else None
        await self.pool.execute(
            """
            INSERT INTO ticket_faqs (guild_id, question, answer, embedding)
            VALUES ($1, $2, $3, $4)
            """,
            guild_id,
            question.strip(),
            answer.strip(),
            emb_json,
        )
        return True, "FAQ successfully added."

    async def delete_ticket_faq(self, guild_id: int, faq_id: int) -> bool:
        res = await self.pool.execute(
            "DELETE FROM ticket_faqs WHERE guild_id = $1 AND id = $2",
            guild_id,
            faq_id,
        )
        return "DELETE 1" in res

    # --- AutoLog Configuration & Aggregated Stats ---
    async def get_autolog_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the AutoLog configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, enabled,
                   log_bans, log_kicks, log_timeouts, log_unbans, log_slowmode,
                   log_member_joins, log_member_leaves, log_member_role_changes, log_member_nick_changes,
                   log_message_deletes, log_message_edits, log_bulk_deletes,
                   log_channel_updates, log_role_updates, log_server_updates, log_invite_events,
                   log_voice_events, log_automod
            FROM autolog_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "enabled": True,
                "log_bans": True,
                "log_kicks": True,
                "log_timeouts": True,
                "log_unbans": True,
                "log_slowmode": True,
                "log_member_joins": True,
                "log_member_leaves": True,
                "log_member_role_changes": True,
                "log_member_nick_changes": True,
                "log_message_deletes": True,
                "log_message_edits": True,
                "log_bulk_deletes": True,
                "log_channel_updates": True,
                "log_role_updates": True,
                "log_server_updates": True,
                "log_invite_events": True,
                "log_voice_events": True,
                "log_automod": True,
            }

        return {
            "guild_id": guild_id,
            "channel_id": row["channel_id"],
            "enabled": bool(row["enabled"]),
            "log_bans": bool(row["log_bans"]),
            "log_kicks": bool(row["log_kicks"]),
            "log_timeouts": bool(row["log_timeouts"]),
            "log_unbans": bool(row["log_unbans"]),
            "log_slowmode": bool(row["log_slowmode"]),
            "log_member_joins": bool(row["log_member_joins"]),
            "log_member_leaves": bool(row["log_member_leaves"]),
            "log_member_role_changes": bool(row["log_member_role_changes"]),
            "log_member_nick_changes": bool(row["log_member_nick_changes"]),
            "log_message_deletes": bool(row["log_message_deletes"]),
            "log_message_edits": bool(row["log_message_edits"]),
            "log_bulk_deletes": bool(row["log_bulk_deletes"]),
            "log_channel_updates": bool(row["log_channel_updates"]),
            "log_role_updates": bool(row["log_role_updates"]),
            "log_server_updates": bool(row["log_server_updates"]),
            "log_invite_events": bool(row["log_invite_events"]),
            "log_voice_events": bool(row["log_voice_events"]),
            "log_automod": bool(row["log_automod"]),
        }

    async def update_autolog_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of AutoLog configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + f", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO autolog_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    async def set_autolog_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        """Set or disable the primary master AutoLog channel for a guild."""
        await self.update_autolog_config(guild_id, channel_id=channel_id)

    async def increment_autolog_count(self, guild_id: int, event_category: str, event_type: str) -> None:
        """Increment the daily event counter for an autolog event."""
        try:
            await self.pool.execute(
                """
                INSERT INTO autolog_events_daily (guild_id, event_category, event_type, day, count)
                VALUES ($1, $2, $3, CURRENT_DATE, 1)
                ON CONFLICT (guild_id, event_type, day)
                DO UPDATE SET count = autolog_events_daily.count + 1
                """,
                guild_id,
                event_category,
                event_type,
            )
        except Exception:
            pass

    async def get_autolog_stats_summary(self, guild_id: int, days: int = 7) -> Dict[str, Any]:
        """Aggregate event counts by category and type over the past N days and today."""
        today_rows = await self.pool.fetch(
            """
            SELECT event_category, event_type, SUM(count) as total
            FROM autolog_events_daily
            WHERE guild_id = $1 AND day = CURRENT_DATE
            GROUP BY event_category, event_type
            ORDER BY total DESC
            """,
            guild_id,
        )

        weekly_rows = await self.pool.fetch(
            """
            SELECT event_category, event_type, SUM(count) as total
            FROM autolog_events_daily
            WHERE guild_id = $1 AND day >= CURRENT_DATE - ($2 * INTERVAL '1 day')
            GROUP BY event_category, event_type
            ORDER BY total DESC
            """,
            guild_id,
            days,
        )

        today_counts = {r["event_type"]: int(r["total"]) for r in today_rows}
        today_category = {}
        for r in today_rows:
            cat = r["event_category"]
            today_category[cat] = today_category.get(cat, 0) + int(r["total"])

        weekly_counts = {r["event_type"]: int(r["total"]) for r in weekly_rows}
        weekly_category = {}
        for r in weekly_rows:
            cat = r["event_category"]
            weekly_category[cat] = weekly_category.get(cat, 0) + int(r["total"])

        return {
            "today_total": sum(today_counts.values()),
            "weekly_total": sum(weekly_counts.values()),
            "today_by_category": today_category,
            "weekly_by_category": weekly_category,
            "today_by_type": today_counts,
            "weekly_by_type": weekly_counts,
        }

    # --- Dehoist Configuration ---
    async def get_dehoist_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the Dehoist configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT auto_dehoist_enabled, action_mode, fallback_name,
                   custom_hoist_chars, exempt_roles, ignore_bots, log_actions
            FROM dehoist_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "auto_dehoist_enabled": False,
                "action_mode": "strip",
                "fallback_name": "Dehoisted {username}",
                "custom_hoist_chars": "",
                "exempt_roles": [],
                "ignore_bots": True,
                "log_actions": True,
            }

        exempt_roles = row["exempt_roles"]
        if isinstance(exempt_roles, str):
            try:
                exempt_roles = json.loads(exempt_roles)
            except Exception:
                exempt_roles = []
        elif not isinstance(exempt_roles, list):
            exempt_roles = []

        return {
            "guild_id": guild_id,
            "auto_dehoist_enabled": bool(row["auto_dehoist_enabled"]),
            "action_mode": str(row["action_mode"] or "strip"),
            "fallback_name": str(row["fallback_name"] or "Dehoisted {username}"),
            "custom_hoist_chars": str(row["custom_hoist_chars"] or ""),
            "exempt_roles": exempt_roles,
            "ignore_bots": bool(row["ignore_bots"]),
            "log_actions": bool(row["log_actions"]),
        }

    async def update_dehoist_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of Dehoist configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            if key == "exempt_roles" and isinstance(val, (list, tuple, set)):
                val = json.dumps(list(val))
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + f", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO dehoist_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    # --- Starboard ---
    async def get_starboard_config(self, guild_id: int) -> Dict[str, Any]:
        """Retrieve the Starboard configuration for a guild with default fallbacks."""
        row = await self.pool.fetchrow(
            """
            SELECT channel_id, star_emoji, threshold, ignore_channels,
                   allow_self_star, allow_bots, enabled
            FROM starboard_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "guild_id": guild_id,
                "channel_id": None,
                "star_emoji": "⭐",
                "threshold": 3,
                "ignore_channels": [],
                "allow_self_star": True,
                "allow_bots": False,
                "enabled": True,
            }

        ignore_channels = row["ignore_channels"]
        if isinstance(ignore_channels, str):
            try:
                ignore_channels = json.loads(ignore_channels)
            except Exception:
                ignore_channels = []
        elif not isinstance(ignore_channels, list):
            ignore_channels = []

        return {
            "guild_id": guild_id,
            "channel_id": row["channel_id"],
            "star_emoji": str(row["star_emoji"] or "⭐"),
            "threshold": int(row["threshold"] or 3),
            "ignore_channels": [int(c) for c in ignore_channels],
            "allow_self_star": bool(row["allow_self_star"]),
            "allow_bots": bool(row["allow_bots"]),
            "enabled": bool(row["enabled"]),
        }

    async def update_starboard_config(self, guild_id: int, **kwargs) -> None:
        """Update any subset of Starboard configuration parameters atomically."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            if key == "ignore_channels" and isinstance(val, (list, tuple, set)):
                val = json.dumps([int(c) for c in val])
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + ", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO starboard_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    async def get_starboard_entry(self, message_id: int) -> Optional[Dict[str, Any]]:
        """Retrieve the starboard mapping entry for an original message, if starred."""
        row = await self.pool.fetchrow(
            """
            SELECT message_id, guild_id, channel_id, author_id,
                   starboard_channel_id, starboard_message_id, star_count
            FROM starboard_messages
            WHERE message_id = $1
            """,
            message_id,
        )
        return dict(row) if row else None

    async def upsert_starboard_entry(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        author_id: int,
        starboard_channel_id: int,
        starboard_message_id: int,
        star_count: int,
    ) -> None:
        """Insert or refresh the starboard mapping row for a newly posted starboard message."""
        await self.pool.execute(
            """
            INSERT INTO starboard_messages
                (guild_id, channel_id, message_id, author_id, starboard_channel_id, starboard_message_id, star_count)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (message_id) DO UPDATE SET
                starboard_channel_id = EXCLUDED.starboard_channel_id,
                starboard_message_id = EXCLUDED.starboard_message_id,
                star_count = EXCLUDED.star_count,
                updated_at = NOW()
            """,
            guild_id, channel_id, message_id, author_id, starboard_channel_id, starboard_message_id, star_count,
        )

    async def update_starboard_count(self, message_id: int, star_count: int) -> None:
        """Persist the latest star count for a tracked starred message."""
        await self.pool.execute(
            """
            UPDATE starboard_messages
            SET star_count = $2, updated_at = NOW()
            WHERE message_id = $1
            """,
            message_id, star_count,
        )

    async def get_starboard_leaderboard(self, guild_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Top most-starred authors in a guild, ranked by cumulative stars received."""
        rows = await self.pool.fetch(
            """
            SELECT author_id,
                   COUNT(*)::int AS starred_messages,
                   COALESCE(SUM(star_count), 0)::int AS total_stars
            FROM starboard_messages
            WHERE guild_id = $1
            GROUP BY author_id
            ORDER BY total_stars DESC, starred_messages DESC
            LIMIT $2
            """,
            guild_id, limit,
        )
        return [dict(r) for r in rows]

    async def get_starboard_top_messages(self, guild_id: int, limit: int = 3) -> List[Dict[str, Any]]:
        """Highest-starred individual messages in a guild."""
        rows = await self.pool.fetch(
            """
            SELECT message_id, channel_id, author_id, star_count
            FROM starboard_messages
            WHERE guild_id = $1
            ORDER BY star_count DESC, starred_at DESC
            LIMIT $2
            """,
            guild_id, limit,
        )
        return [dict(r) for r in rows]

    async def get_starboard_stats(self, guild_id: int) -> Dict[str, int]:
        """Aggregate starboard totals for a guild."""
        row = await self.pool.fetchrow(
            """
            SELECT COUNT(*)::int AS starred_messages,
                   COALESCE(SUM(star_count), 0)::int AS total_stars,
                   COUNT(DISTINCT author_id)::int AS unique_authors
            FROM starboard_messages
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {"starred_messages": 0, "total_stars": 0, "unique_authors": 0}
        return dict(row)

    # --- Timezone & Reminder System ---
    async def get_user_timezone(self, user_id: int) -> str:
        """Fetch user's configured IANA timezone name, defaulting to 'UTC'."""
        row = await self.pool.fetchrow(
            "SELECT timezone FROM user_timezones WHERE user_id = $1",
            user_id,
        )
        return row["timezone"] if row and row["timezone"] else "UTC"

    async def set_user_timezone(self, user_id: int, timezone: str) -> None:
        """Set or update user's configured IANA timezone name."""
        await self.pool.execute(
            """
            INSERT INTO user_timezones (user_id, timezone, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id)
            DO UPDATE SET timezone = EXCLUDED.timezone, updated_at = NOW()
            """,
            user_id,
            timezone,
        )

    async def create_reminder(
        self,
        user_id: int,
        guild_id: Optional[int],
        channel_id: Optional[int],
        message: str,
        ends_at: datetime,
        recurrence: Optional[str] = None,
        category: str = "general",
    ) -> int:
        """Create a new reminder and return its generated ID."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO reminders (user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'active', NOW())
            RETURNING reminder_id
            """,
            user_id,
            guild_id,
            channel_id,
            message,
            ends_at,
            recurrence,
            category.lower(),
        )
        return row["reminder_id"] if row else 0

    async def get_active_reminders_due(self, now: Optional[datetime] = None) -> List[asyncpg.Record]:
        """Fetch all active reminders that have passed their ends_at time."""
        if now is None:
            now = datetime.now(timezone.utc)
        return await self.pool.fetch(
            """
            SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, created_at
            FROM reminders
            WHERE status = 'active' AND ends_at <= $1
            ORDER BY ends_at ASC
            LIMIT 100
            """,
            now,
        )

    async def get_active_reminder_count(self, user_id: int) -> int:
        """Count how many active reminders a user currently has."""
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1 AND status = 'active'",
            user_id,
        )
        return int(row["count"]) if row else 0

    async def get_reminders_by_user(
        self,
        user_id: int,
        status: Optional[str] = None,
        limit: int = 5,
        offset: int = 0,
    ) -> List[asyncpg.Record]:
        """Fetch a paginated list of reminders for a given user with optional status filtering."""
        if status:
            query = """
                SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
                FROM reminders
                WHERE user_id = $1 AND status = $2
                ORDER BY ends_at ASC, reminder_id DESC
                LIMIT $3 OFFSET $4
            """
            return await self.pool.fetch(query, user_id, status, limit, offset)
        else:
            query = """
                SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
                FROM reminders
                WHERE user_id = $1
                ORDER BY ends_at ASC, reminder_id DESC
                LIMIT $2 OFFSET $3
            """
            return await self.pool.fetch(query, user_id, limit, offset)

    async def get_total_reminders_count_by_user(
        self,
        user_id: int,
        status: Optional[str] = None,
    ) -> int:
        """Count total reminders matching filters for pagination math."""
        if status:
            query = "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1 AND status = $2"
            row = await self.pool.fetchrow(query, user_id, status)
        else:
            query = "SELECT COUNT(*) as count FROM reminders WHERE user_id = $1"
            row = await self.pool.fetchrow(query, user_id)
        return int(row["count"]) if row else 0

    async def get_reminder(self, reminder_id: int) -> Optional[asyncpg.Record]:
        """Fetch a single reminder record by its primary key ID."""
        return await self.pool.fetchrow(
            """
            SELECT reminder_id, user_id, guild_id, channel_id, message, ends_at, recurrence, category, status, created_at
            FROM reminders
            WHERE reminder_id = $1
            """,
            reminder_id,
        )

    async def update_reminder_status(self, reminder_id: int, status: str) -> None:
        """Update the status of a reminder (e.g. 'completed', 'canceled', 'active')."""
        await self.pool.execute(
            "UPDATE reminders SET status = $2 WHERE reminder_id = $1",
            reminder_id,
            status,
        )

    async def reschedule_reminder(self, reminder_id: int, new_ends_at: datetime, new_status: str = "active") -> None:
        """Reschedule a reminder to a new ends_at timestamp and set its status."""
        await self.pool.execute(
            "UPDATE reminders SET ends_at = $2, status = $3 WHERE reminder_id = $1",
            reminder_id,
            new_ends_at,
            new_status,
        )

    async def delete_reminder(self, reminder_id: int, user_id: Optional[int] = None) -> bool:
        """Delete or cancel a reminder. If user_id is provided, only cancels if owned by user."""
        if user_id is not None:
            res = await self.pool.execute(
                "UPDATE reminders SET status = 'canceled' WHERE reminder_id = $1 AND user_id = $2",
                reminder_id,
                user_id,
            )
            return res == "UPDATE 1"
        else:
            res = await self.pool.execute(
                "UPDATE reminders SET status = 'canceled' WHERE reminder_id = $1",
                reminder_id,
            )
            return res == "UPDATE 1"

    # --- Guild Voice Message Transcription Settings ---
    async def get_guild_transcribe_setting(self, guild_id: int) -> bool:
        """Fetch whether auto-transcription of voice messages is enabled for the guild."""
        row = await self.pool.fetchrow(
            "SELECT enabled FROM guild_transcribe_settings WHERE guild_id = $1",
            guild_id,
        )
        return row["enabled"] if row is not None else True

    async def set_guild_transcribe_setting(self, guild_id: int, enabled: bool) -> None:
        """Update auto-transcription setting for the guild."""
        await self.pool.execute(
            """
            INSERT INTO guild_transcribe_settings (guild_id, enabled, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (guild_id) DO UPDATE SET enabled = $2, updated_at = NOW()
            """,
            guild_id,
            enabled,
        )

    # --- Invite Tracking System ---
    async def get_invite_config(self, guild_id: int) -> Dict[str, Any]:
        """Fetch invite tracking configuration for a guild with defaults."""
        row = await self.pool.fetchrow(
            """
            SELECT enabled, fake_threshold_days, dont_count_rejoins
            FROM invite_config
            WHERE guild_id = $1
            """,
            guild_id,
        )
        if not row:
            return {
                "enabled": True,
                "fake_threshold_days": 3,
                "dont_count_rejoins": True,
            }
        return {
            "enabled": bool(row["enabled"]),
            "fake_threshold_days": int(row["fake_threshold_days"]),
            "dont_count_rejoins": bool(row["dont_count_rejoins"]),
        }

    async def update_invite_config(self, guild_id: int, **kwargs) -> None:
        """Update invite tracking configuration for a guild."""
        if not kwargs:
            return

        columns = []
        values = [guild_id]
        idx = 2

        for key, val in kwargs.items():
            columns.append(f"{key} = ${idx}")
            values.append(val)
            idx += 1

        cols_str = ", ".join(columns) + ", updated_at = NOW()"
        insert_cols = ", ".join(["guild_id"] + list(kwargs.keys()))
        insert_vals = ", ".join([f"${i}" for i in range(1, idx)])

        query = f"""
            INSERT INTO invite_config ({insert_cols})
            VALUES ({insert_vals})
            ON CONFLICT (guild_id) DO UPDATE SET {cols_str}
        """
        await self.pool.execute(query, *values)

    async def get_invite_roles(self, guild_id: int) -> List[asyncpg.Record]:
        """Fetch all invite role milestone tiers for a guild ordered by threshold ascending."""
        return await self.pool.fetch(
            """
            SELECT role_id, threshold
            FROM invite_roles
            WHERE guild_id = $1
            ORDER BY threshold ASC
            """,
            guild_id,
        )

    async def add_invite_role(self, guild_id: int, role_id: int, threshold: int) -> None:
        """Add or update an invite role milestone tier."""
        await self.pool.execute(
            """
            INSERT INTO invite_roles (guild_id, role_id, threshold)
            VALUES ($1, $2, $3)
            ON CONFLICT (guild_id, role_id) DO UPDATE SET threshold = $3, created_at = NOW()
            """,
            guild_id,
            role_id,
            threshold,
        )

    async def remove_invite_role(self, guild_id: int, role_id: int) -> bool:
        """Remove an invite role milestone tier."""
        res = await self.pool.execute(
            "DELETE FROM invite_roles WHERE guild_id = $1 AND role_id = $2",
            guild_id,
            role_id,
        )
        return "DELETE 1" in res

    async def get_user_invites(self, guild_id: int, user_id: int) -> Dict[str, int]:
        """Fetch regular, leaves, fakes, and calculated net invites for a user."""
        row = await self.pool.fetchrow(
            """
            SELECT regular, leaves, fakes
            FROM member_invites
            WHERE guild_id = $1 AND user_id = $2
            """,
            guild_id,
            user_id,
        )
        if not row:
            return {"regular": 0, "leaves": 0, "fakes": 0, "net": 0}
        reg = int(row["regular"] or 0)
        leaves = int(row["leaves"] or 0)
        fakes = int(row["fakes"] or 0)
        net = reg - leaves - fakes
        return {"regular": reg, "leaves": leaves, "fakes": fakes, "net": net}

    async def get_user_invite_rank(self, guild_id: int, user_id: int) -> Tuple[int, int]:
        """Return (user_rank, total_recruiters) in the guild based on Net Invites."""
        records = await self.pool.fetch(
            """
            SELECT user_id, (regular - leaves - fakes) as net
            FROM member_invites
            WHERE guild_id = $1 AND regular > 0
            ORDER BY net DESC, regular DESC, user_id ASC
            """,
            guild_id,
        )
        total = len(records)
        for rank, rec in enumerate(records, start=1):
            if rec["user_id"] == user_id:
                return rank, total
        return 0, total

    async def get_invite_leaderboard(
        self,
        guild_id: int,
        limit: int = 10,
        offset: int = 0,
        since_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch paginated top recruiters in a guild ordered by Net Invites with optional time filter."""
        if since_dt:
            rows = await self.pool.fetch(
                """
                SELECT
                    inviter_id as user_id,
                    COUNT(*) as regular,
                    COUNT(*) FILTER (WHERE is_left = TRUE) as leaves,
                    COUNT(*) FILTER (WHERE is_fake = TRUE) as fakes,
                    (COUNT(*) - COUNT(*) FILTER (WHERE is_left = TRUE) - COUNT(*) FILTER (WHERE is_fake = TRUE)) as net
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id IS NOT NULL AND source_type = 'invite' AND joined_at >= $2
                GROUP BY inviter_id
                ORDER BY net DESC, regular DESC, user_id ASC
                LIMIT $3 OFFSET $4
                """,
                guild_id,
                since_dt,
                limit,
                offset,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT user_id, regular, leaves, fakes, (regular - leaves - fakes) as net
                FROM member_invites
                WHERE guild_id = $1 AND regular > 0
                ORDER BY net DESC, regular DESC, user_id ASC
                LIMIT $2 OFFSET $3
                """,
                guild_id,
                limit,
                offset,
            )
        return [
            {
                "user_id": row["user_id"],
                "regular": int(row["regular"]),
                "leaves": int(row["leaves"]),
                "fakes": int(row["fakes"]),
                "net": int(row["net"]),
            }
            for row in rows
        ]

    async def get_total_recruiters_count(self, guild_id: int, since_dt: Optional[datetime] = None) -> int:
        """Count total members with at least 1 regular invite."""
        if since_dt:
            row = await self.pool.fetchrow(
                """
                SELECT COUNT(DISTINCT inviter_id) as count
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id IS NOT NULL AND source_type = 'invite' AND joined_at >= $2
                """,
                guild_id,
                since_dt,
            )
        else:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM member_invites WHERE guild_id = $1 AND regular > 0",
                guild_id,
            )
        return int(row["count"]) if row else 0

    async def get_guild_vanity_join_count(self, guild_id: int, since_dt: Optional[datetime] = None) -> int:
        """Count total joins attributed to the vanity URL."""
        if since_dt:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM invite_joins_ledger WHERE guild_id = $1 AND source_type = 'vanity' AND joined_at >= $2",
                guild_id,
                since_dt,
            )
        else:
            row = await self.pool.fetchrow(
                "SELECT COUNT(*) as count FROM invite_joins_ledger WHERE guild_id = $1 AND source_type = 'vanity'",
                guild_id,
            )
        return int(row["count"]) if row else 0

    async def get_user_invite_codes_summary(self, guild_id: int, user_id: int) -> List[Dict[str, Any]]:
        """Fetch all invite codes used under this user and their join counts."""
        rows = await self.pool.fetch(
            """
            SELECT
                COALESCE(invite_code, 'Unknown') as code,
                COUNT(*) as uses,
                COUNT(*) FILTER (WHERE is_fake = TRUE) as fakes,
                COUNT(*) FILTER (WHERE is_left = TRUE) as leaves,
                MIN(joined_at) as first_used,
                MAX(joined_at) as last_used
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND inviter_id = $2 AND source_type = 'invite'
            GROUP BY invite_code
            ORDER BY uses DESC, last_used DESC
            """,
            guild_id,
            user_id,
        )
        return [
            {
                "code": r["code"],
                "uses": int(r["uses"]),
                "fakes": int(r["fakes"]),
                "leaves": int(r["leaves"]),
                "first_used": r["first_used"],
                "last_used": r["last_used"],
            }
            for r in rows
        ]

    async def get_all_guild_recruiters(self, guild_id: int) -> List[int]:
        """Fetch all unique recruiter user IDs in a guild."""
        rows = await self.pool.fetch(
            "SELECT user_id FROM member_invites WHERE guild_id = $1 AND regular > 0",
            guild_id,
        )
        return [r["user_id"] for r in rows]

    async def has_user_joined_before(self, guild_id: int, user_id: int) -> bool:
        """Check if user has a prior record in the guild's join ledger."""
        row = await self.pool.fetchrow(
            "SELECT 1 FROM invite_joins_ledger WHERE guild_id = $1 AND joined_user_id = $2 LIMIT 1",
            guild_id,
            user_id,
        )
        return row is not None

    async def record_member_join(
        self,
        guild_id: int,
        joined_user_id: int,
        inviter_id: Optional[int],
        invite_code: Optional[str],
        source_type: str = "invite",
        is_fake: bool = False,
        fake_reason: Optional[str] = None,
        is_rejoin: bool = False,
    ) -> None:
        """Record a member join in the immutable ledger and update inviter counts."""
        # 1. Insert into ledger
        await self.pool.execute(
            """
            INSERT INTO invite_joins_ledger (
                guild_id, joined_user_id, inviter_id, invite_code,
                source_type, is_fake, fake_reason, is_rejoin, joined_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW())
            """,
            guild_id,
            joined_user_id,
            inviter_id,
            invite_code,
            source_type,
            is_fake,
            fake_reason,
            is_rejoin,
        )

        # 2. Update inviter stats if attributed to a valid human inviter
        if inviter_id and inviter_id != joined_user_id and source_type == "invite":
            fake_inc = 1 if is_fake else 0
            await self.pool.execute(
                """
                INSERT INTO member_invites (guild_id, user_id, regular, leaves, fakes, updated_at)
                VALUES ($1, $2, 1, 0, $3, NOW())
                ON CONFLICT (guild_id, user_id) DO UPDATE SET
                    regular = member_invites.regular + 1,
                    fakes = member_invites.fakes + $3,
                    updated_at = NOW()
                """,
                guild_id,
                inviter_id,
                fake_inc,
            )

    async def record_member_leave(self, guild_id: int, joined_user_id: int) -> Optional[int]:
        """
        Record a member leave: marks latest active ledger row as left and increments inviter's leave count.
        Returns inviter_id if one was found.
        """
        # Find latest active join record
        row = await self.pool.fetchrow(
            """
            SELECT id, inviter_id, source_type
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND joined_user_id = $2 AND is_left = FALSE
            ORDER BY joined_at DESC
            LIMIT 1
            """,
            guild_id,
            joined_user_id,
        )
        if not row:
            return None

        ledger_id = row["id"]
        inviter_id = row["inviter_id"]
        source_type = row["source_type"]

        # Mark ledger row as left
        await self.pool.execute(
            "UPDATE invite_joins_ledger SET is_left = TRUE, left_at = NOW() WHERE id = $1",
            ledger_id,
        )

        # Increment leaves count for the inviter
        if inviter_id and source_type == "invite":
            await self.pool.execute(
                """
                UPDATE member_invites
                SET leaves = leaves + 1, updated_at = NOW()
                WHERE guild_id = $1 AND user_id = $2
                """,
                guild_id,
                inviter_id,
            )
            return inviter_id

        return None

    async def record_guild_member_count(self, guild_id: int, member_count: int) -> None:
        """Record a time-series snapshot of the server's total member count."""
        await self.pool.execute(
            """
            INSERT INTO guild_member_count_history (guild_id, member_count, recorded_at)
            VALUES ($1, $2, NOW())
            """,
            guild_id,
            member_count,
        )

    async def get_guild_member_count_history(
        self,
        guild_id: int,
        since_dt: Optional[datetime] = None,
    ) -> List[asyncpg.Record]:
        """Fetch member count history for time-series graphing."""
        if since_dt:
            return await self.pool.fetch(
                """
                SELECT member_count, recorded_at
                FROM guild_member_count_history
                WHERE guild_id = $1 AND recorded_at >= $2
                ORDER BY recorded_at ASC
                """,
                guild_id,
                since_dt,
            )
        return await self.pool.fetch(
            """
            SELECT member_count, recorded_at
            FROM guild_member_count_history
            WHERE guild_id = $1
            ORDER BY recorded_at ASC
            """,
            guild_id,
        )

    async def get_user_invite_history(
        self,
        guild_id: int,
        user_id: int,
        since_dt: Optional[datetime] = None,
    ) -> List[asyncpg.Record]:
        """Fetch joins and leaves attributed to a specific inviter for time-series graphing."""
        if since_dt:
            return await self.pool.fetch(
                """
                SELECT is_fake, is_left, joined_at, left_at
                FROM invite_joins_ledger
                WHERE guild_id = $1 AND inviter_id = $2 AND joined_at >= $3
                ORDER BY joined_at ASC
                """,
                guild_id,
                user_id,
                since_dt,
            )
        return await self.pool.fetch(
            """
            SELECT is_fake, is_left, joined_at, left_at
            FROM invite_joins_ledger
            WHERE guild_id = $1 AND inviter_id = $2
            ORDER BY joined_at ASC
            """,
            guild_id,
            user_id,
        )

    async def get_guild_invite_analytics(
        self,
        guild_id: int,
        since_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Fetch high-level server invite analytics."""
        time_clause = "AND joined_at >= $2" if since_dt else ""
        params: List[Any] = [guild_id]
        if since_dt:
            params.append(since_dt)

        row = await self.pool.fetchrow(
            f"""
            SELECT
                COUNT(*) as total_joins,
                COUNT(*) FILTER (WHERE is_fake = TRUE) as total_fakes,
                COUNT(*) FILTER (WHERE is_left = TRUE) as total_leaves,
                COUNT(*) FILTER (WHERE source_type = 'vanity') as vanity_joins,
                COUNT(DISTINCT inviter_id) FILTER (WHERE inviter_id IS NOT NULL) as active_recruiters
            FROM invite_joins_ledger
            WHERE guild_id = $1 {time_clause}
            """,
            *params,
        )
        if not row:
            return {
                "total_joins": 0,
                "total_fakes": 0,
                "total_leaves": 0,
                "net_growth": 0,
                "vanity_joins": 0,
                "active_recruiters": 0,
            }

        t_joins = int(row["total_joins"] or 0)
        t_fakes = int(row["total_fakes"] or 0)
        t_leaves = int(row["total_leaves"] or 0)
        return {
            "total_joins": t_joins,
            "total_fakes": t_fakes,
            "total_leaves": t_leaves,
            "net_growth": t_joins - t_leaves,
            "vanity_joins": int(row["vanity_joins"] or 0),
            "active_recruiters": int(row["active_recruiters"] or 0),
        }

    # --- Global Blacklists (Users / Guilds) ---
    async def add_blacklist(self, target_id: int, target_type: str, reason: str, created_by: int) -> None:
        """Adds or updates a blacklist entry for a user or guild."""
        await self.pool.execute(
            """
            INSERT INTO bot_blacklists (target_id, target_type, reason, created_by, created_at)
            VALUES ($1, $2, $3, $4, NOW())
            ON CONFLICT (target_id, target_type)
            DO UPDATE SET reason = EXCLUDED.reason, created_by = EXCLUDED.created_by, created_at = NOW();
            """,
            target_id,
            target_type.lower(),
            reason or "Violation of bot rules / abuse",
            created_by,
        )

    async def remove_blacklist(self, target_id: int, target_type: str) -> bool:
        """Removes a blacklist entry for a user or guild. Returns True if removed."""
        res = await self.pool.execute(
            """
            DELETE FROM bot_blacklists
            WHERE target_id = $1 AND target_type = $2;
            """,
            target_id,
            target_type.lower(),
        )
        return "DELETE 1" in res

    async def load_all_blacklists(self) -> list[asyncpg.Record]:
        """Fetches all active blacklist entries."""
        return await self.pool.fetch(
            """
            SELECT target_id, target_type, reason, created_at, created_by
            FROM bot_blacklists
            ORDER BY created_at DESC;
            """
        )

    async def get_blacklist_details(self, target_id: int, target_type: str) -> Optional[asyncpg.Record]:
        """Gets detailed blacklist info for a single user or guild."""
        return await self.pool.fetchrow(
            """
            SELECT target_id, target_type, reason, created_at, created_by
            FROM bot_blacklists
            WHERE target_id = $1 AND target_type = $2;
            """,
            target_id,
            target_type.lower(),
        )

    # --- Feeds System (Reddit, etc.) ---
    async def get_guild_feed_subscriptions(self, guild_id: int) -> List[asyncpg.Record]:
        """Fetches all feed subscriptions for a specific guild."""
        return await self.pool.fetch(
            """
            SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors,
                   created_at, updated_at
            FROM feed_subscriptions
            WHERE guild_id = $1
            ORDER BY created_at ASC;
            """,
            guild_id,
        )

    async def get_feed_subscription(self, feed_id: int) -> Optional[asyncpg.Record]:
        """Fetches a single feed subscription by ID."""
        return await self.pool.fetchrow(
            """
            SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors,
                   created_at, updated_at
            FROM feed_subscriptions
            WHERE id = $1;
            """,
            feed_id,
        )

    async def get_guild_feed_count(self, guild_id: int) -> int:
        """Returns total active feed count for a guild."""
        row = await self.pool.fetchrow(
            "SELECT COUNT(*) as count FROM feed_subscriptions WHERE guild_id = $1",
            guild_id,
        )
        return row["count"] if row else 0

    async def create_feed_subscription(
        self,
        guild_id: int,
        channel_id: int,
        feed_type: str,
        source_id: str,
        ping_role_id: Optional[int] = None,
        custom_message: Optional[str] = None,
        flair_filter: Optional[str] = None,
        use_webhook: bool = False,
    ) -> int:
        """Creates a new feed subscription and returns its ID."""
        feed_type_clean = feed_type.strip().lower()
        if feed_type_clean == "reddit":
            clean_source = source_id.strip().lower().removeprefix("r/").removeprefix("/")
        else:
            clean_source = source_id.strip()

        row = await self.pool.fetchrow(
            """
            INSERT INTO feed_subscriptions (
                guild_id, channel_id, feed_type, source_id, ping_role_id,
                custom_message, flair_filter, use_webhook, total_posts_delivered,
                enabled, created_at, updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0, TRUE, NOW(), NOW())
            RETURNING id;
            """,
            guild_id,
            channel_id,
            feed_type_clean,
            clean_source,
            ping_role_id,
            custom_message,
            flair_filter.strip() if flair_filter else None,
            use_webhook,
        )
        return row["id"]

    async def update_feed_subscription(self, feed_id: int, **kwargs: Any) -> None:
        """Dynamically updates fields for a feed subscription."""
        if not kwargs:
            return

        set_clauses = []
        values = []
        for i, (key, value) in enumerate(kwargs.items(), start=1):
            if key == "source_id" and isinstance(value, str):
                value = value.strip().removeprefix("r/").removeprefix("/")
            elif key == "flair_filter" and isinstance(value, str):
                value = value.strip() if value.strip() else None
            set_clauses.append(f"{key} = ${i}")
            values.append(value)

        set_clauses.append(f"updated_at = NOW()")
        query = f"UPDATE feed_subscriptions SET {', '.join(set_clauses)} WHERE id = ${len(values) + 1};"
        values.append(feed_id)
        await self.pool.execute(query, *values)

    async def delete_feed_subscription(self, feed_id: int) -> bool:
        """Deletes a feed subscription by ID. Associated seen posts are deleted via cascade."""
        res = await self.pool.execute("DELETE FROM feed_subscriptions WHERE id = $1;", feed_id)
        return "DELETE 1" in res

    async def get_all_active_feed_subscriptions(self) -> List[asyncpg.Record]:
        """Fetches all active feed subscriptions across all guilds."""
        return await self.pool.fetch(
            """
            SELECT id, guild_id, channel_id, feed_type, source_id, ping_role_id,
                   custom_message, flair_filter, use_webhook, total_posts_delivered,
                   enabled, last_error, consecutive_errors,
                   created_at, updated_at
            FROM feed_subscriptions
            WHERE enabled = TRUE
            ORDER BY source_id ASC;
            """
        )

    async def get_seen_post_ids(self, feed_id: int, post_ids: List[str]) -> set[str]:
        """Returns the subset of post_ids that have already been seen for a feed."""
        if not post_ids:
            return set()
        rows = await self.pool.fetch(
            """
            SELECT post_id FROM feed_seen_posts
            WHERE feed_id = $1 AND post_id = ANY($2::varchar[]);
            """,
            feed_id,
            post_ids,
        )
        return {r["post_id"] for r in rows}

    async def mark_posts_seen(self, feed_id: int, post_ids: List[str]) -> None:
        """Marks a batch of post IDs as seen for a feed."""
        if not post_ids:
            return
        records = [(feed_id, pid) for pid in post_ids]
        await self.pool.executemany(
            """
            INSERT INTO feed_seen_posts (feed_id, post_id, seen_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (feed_id, post_id) DO NOTHING;
            """,
            records,
        )

    async def increment_feed_posts_delivered(self, feed_id: int, count: int = 1) -> None:
        """Increments the total posts delivered counter for a feed."""
        await self.pool.execute(
            """
            UPDATE feed_subscriptions
            SET total_posts_delivered = total_posts_delivered + $2,
                updated_at = NOW()
            WHERE id = $1;
            """,
            feed_id,
            count,
        )

    async def record_feed_error(self, feed_id: int, error_msg: str, auto_pause_threshold: int = 5) -> None:
        """Records an error for a feed and auto-disables if threshold reached."""
        await self.pool.execute(
            """
            UPDATE feed_subscriptions
            SET last_error = $2,
                consecutive_errors = consecutive_errors + 1,
                enabled = CASE WHEN consecutive_errors + 1 >= $3 THEN FALSE ELSE enabled END,
                updated_at = NOW()
            WHERE id = $1;
            """,
            feed_id,
            error_msg[:255],
            auto_pause_threshold,
        )

    async def clear_feed_error(self, feed_id: int) -> None:
        """Clears error state for a feed when a dispatch succeeds."""
        await self.pool.execute(
            """
            UPDATE feed_subscriptions
            SET last_error = NULL,
                consecutive_errors = 0,
                updated_at = NOW()
            WHERE id = $1 AND (last_error IS NOT NULL OR consecutive_errors > 0);
            """,
            feed_id,
        )

    async def prune_old_seen_posts(self, days: int = 7) -> int:
        """Prunes seen post records older than X days to keep table size lean."""
        res = await self.pool.execute(
            """
            DELETE FROM feed_seen_posts
            WHERE seen_at < NOW() - INTERVAL '1 day' * $1;
            """,
            days,
        )
        try:
            return int(res.split(" ")[1])
        except Exception:
            return 0


