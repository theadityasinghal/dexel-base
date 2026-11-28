"""Database schema for Dexel Base. Idempotent DDL, applied on every startup."""

SCHEMA_SQL = """

            CREATE TABLE IF NOT EXISTS ai_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                pre_prompt TEXT DEFAULT '',
                tools_web_search BOOLEAN DEFAULT TRUE,
                tools_admin BOOLEAN DEFAULT TRUE,
                tools_moderation BOOLEAN DEFAULT TRUE,
                tools_economy BOOLEAN DEFAULT TRUE,
                tools_external BOOLEAN DEFAULT TRUE,
                vision_enabled BOOLEAN DEFAULT TRUE,
                audio_enabled BOOLEAN DEFAULT TRUE,
                allow_user_personal_providers BOOLEAN DEFAULT FALSE,
                active_provider_slot INT DEFAULT NULL,
                reply_enabled BOOLEAN DEFAULT TRUE
            );

            CREATE TABLE IF NOT EXISTS guild_ai_providers (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                slot_number INT NOT NULL CHECK (slot_number BETWEEN 1 AND 5),
                provider_type VARCHAR(32) NOT NULL,
                label VARCHAR(64) NOT NULL,
                encrypted_key TEXT NOT NULL,
                model VARCHAR(64) NOT NULL,
                base_url TEXT,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (guild_id, slot_number)
            );

            CREATE TABLE IF NOT EXISTS user_ai_providers (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                slot_number INT NOT NULL CHECK (slot_number BETWEEN 1 AND 5),
                provider_type VARCHAR(32) NOT NULL,
                label VARCHAR(64) NOT NULL,
                encrypted_key TEXT NOT NULL,
                model VARCHAR(64) NOT NULL,
                base_url TEXT,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                UNIQUE (user_id, slot_number)
            );

            CREATE TABLE IF NOT EXISTS user_ai_settings (
                user_id BIGINT PRIMARY KEY,
                active_provider_slot INT DEFAULT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            -- Tokens spent with members' and servers' own API keys, per provider, model and day (/ai usage).
            CREATE TABLE IF NOT EXISTS provider_telemetry (
                entity_type VARCHAR(10) NOT NULL,
                entity_id BIGINT NOT NULL,
                provider_type VARCHAR(32) NOT NULL,
                model VARCHAR(128) NOT NULL,
                prompt_tokens BIGINT NOT NULL DEFAULT 0,
                completion_tokens BIGINT NOT NULL DEFAULT 0,
                total_tokens BIGINT NOT NULL DEFAULT 0,
                request_count INT NOT NULL DEFAULT 0,
                usage_date DATE NOT NULL DEFAULT CURRENT_DATE,
                last_used_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (entity_type, entity_id, provider_type, model, usage_date)
            );

            CREATE TABLE IF NOT EXISTS user_token_usage (
                user_id BIGINT PRIMARY KEY,
                usage_date DATE DEFAULT CURRENT_DATE,
                tokens_used BIGINT DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS guild_token_usage (
                guild_id BIGINT PRIMARY KEY,
                usage_date DATE DEFAULT CURRENT_DATE,
                tokens_used BIGINT DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_memory (
                user_id BIGINT PRIMARY KEY,
                memory TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_about_me (
                user_id BIGINT PRIMARY KEY,
                about_me TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS user_command_stats (
                user_id BIGINT PRIMARY KEY,
                total_commands BIGINT DEFAULT 1,
                first_seen_at TIMESTAMPTZ DEFAULT NOW(),
                last_command_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS server_profile (
                guild_id BIGINT PRIMARY KEY,
                rules TEXT NOT NULL DEFAULT '',
                rules_updated_by BIGINT,
                info TEXT NOT NULL DEFAULT '',
                info_updated_by BIGINT,
                censor_mode TEXT NOT NULL DEFAULT 'off' CHECK (censor_mode IN ('off', 'censored', 'clean')),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            -- configGate (config_gates: module -> bool) and commandGate (command_modules / command_commands:
            CREATE TABLE IF NOT EXISTS guild_gates (
                guild_id BIGINT PRIMARY KEY,
                config_gates JSONB NOT NULL DEFAULT '{}'::jsonb,
                command_modules JSONB NOT NULL DEFAULT '{}'::jsonb,
                command_commands JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS bot_blacklists (
                target_id BIGINT NOT NULL,
                target_type VARCHAR(10) NOT NULL,
                reason TEXT DEFAULT 'Violation of bot rules / abuse',
                created_at TIMESTAMPTZ DEFAULT NOW(),
                created_by BIGINT NOT NULL,
                PRIMARY KEY (target_id, target_type)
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
            CREATE INDEX IF NOT EXISTS idx_mod_logs_guild_target ON mod_logs (guild_id, target_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_mod_logs_guild_created ON mod_logs (guild_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_mod_logs_created_at ON mod_logs (created_at DESC);

            CREATE TABLE IF NOT EXISTS temp_bans (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                unban_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_temp_bans_unban_at ON temp_bans (unban_at);

            CREATE TABLE IF NOT EXISTS autolog_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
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
                log_warns BOOLEAN NOT NULL DEFAULT TRUE,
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
            CREATE INDEX IF NOT EXISTS idx_autolog_events_daily_guild_day ON autolog_events_daily (guild_id, day);

            CREATE TABLE IF NOT EXISTS dehoist_config (
                guild_id BIGINT PRIMARY KEY,
                action_mode TEXT DEFAULT 'strip',
                fallback_name TEXT DEFAULT 'Dehoisted {username}',
                custom_hoist_chars TEXT DEFAULT '',
                exempt_roles JSONB DEFAULT '[]'::jsonb,
                ignore_bots BOOLEAN DEFAULT TRUE,
                log_actions BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS guild_activity_settings (
                guild_id BIGINT PRIMARY KEY,
                activity_window_days INT NOT NULL DEFAULT 7,
                remove_old_roles BOOLEAN NOT NULL DEFAULT FALSE,
                notify_dm BOOLEAN NOT NULL DEFAULT TRUE,
                notify_dedicated_channel BOOLEAN NOT NULL DEFAULT FALSE,
                notify_current_channel BOOLEAN NOT NULL DEFAULT FALSE,
                dedicated_channel_id BIGINT DEFAULT NULL,
                role_gain_message TEXT NOT NULL DEFAULT '{user} reached the **{role}** activity tier in **{server}** with **{points}** points!'
            );

            CREATE TABLE IF NOT EXISTS user_activity_hourly (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                hour TIMESTAMPTZ NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                count INT NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, hour, source)
            );

            CREATE INDEX IF NOT EXISTS idx_user_activity_hourly_hour ON user_activity_hourly(hour);

            CREATE TABLE IF NOT EXISTS user_activity_daily (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                day DATE NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                count INT NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, day, source)
            );
            CREATE INDEX IF NOT EXISTS idx_user_activity_daily_day ON user_activity_daily(day);

            CREATE TABLE IF NOT EXISTS user_activity_monthly (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                source VARCHAR(20) NOT NULL,
                month DATE NOT NULL,
                points DOUBLE PRECISION NOT NULL DEFAULT 0,
                count INT NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id, month, source)
            );
            CREATE INDEX IF NOT EXISTS idx_user_activity_monthly_user ON user_activity_monthly(user_id);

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

            CREATE TABLE IF NOT EXISTS activity_multipliers (
                guild_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                multiplier_type VARCHAR(20) NOT NULL,
                multiplier DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                PRIMARY KEY (guild_id, target_id, multiplier_type),
                CONSTRAINT activity_multipliers_type_check CHECK (multiplier_type IN ('channel', 'role', 'text', 'voice', 'base'))
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id BIGINT PRIMARY KEY,
                activity_notifications BOOLEAN NOT NULL DEFAULT TRUE,
                reward_notifications BOOLEAN NOT NULL DEFAULT TRUE,
                memory_storage_opt_out BOOLEAN NOT NULL DEFAULT FALSE,
                activity_tracking_opt_out BOOLEAN NOT NULL DEFAULT FALSE,
                telemetry_opt_out BOOLEAN NOT NULL DEFAULT FALSE,
                timezone VARCHAR(50),
                afk_embed_title TEXT,
                afk_nick_change BOOLEAN NOT NULL DEFAULT TRUE,
                afk_notify_on_clear BOOLEAN NOT NULL DEFAULT TRUE,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS giveaways (
                giveaway_id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL DEFAULT 0,
                host_id BIGINT,
                prize TEXT NOT NULL,
                winner_count INT NOT NULL DEFAULT 1,
                ends_at TIMESTAMPTZ NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'active' CONSTRAINT giveaways_status_check CHECK (status IN
                    ('scheduled', 'active', 'paused', 'concluding', 'decision_pending', 'resolving', 'ended', 'cancelled')),
                max_participants INT,
                min_points INT DEFAULT 0,
                required_role_id BIGINT,
                min_account_age INT DEFAULT 0,
                min_server_age INT DEFAULT 0,
                ticket_multipliers JSONB DEFAULT '{}'::jsonb,
                custom_rules JSONB DEFAULT '[]'::jsonb,
                claim_info TEXT,
                winners JSONB DEFAULT '[]'::jsonb,
                color INT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                blocked_role_id BIGINT,
                paused_at TIMESTAMPTZ,
                giveaway_type VARCHAR(30) NOT NULL DEFAULT 'standard'
                CONSTRAINT giveaways_type_check CHECK (giveaway_type IN ('standard', 'split_or_steal')),
                split_steal_data JSONB DEFAULT '{}'::jsonb,
                decision_deadline TIMESTAMPTZ,
                decision_duration_seconds INT DEFAULT 86400,
                starts_at TIMESTAMPTZ,
                ping_role_id BIGINT
            );

            CREATE INDEX IF NOT EXISTS idx_giveaways_status_ends ON giveaways(status, ends_at);
            CREATE INDEX IF NOT EXISTS idx_giveaways_guild_status ON giveaways(guild_id, status);
            CREATE INDEX IF NOT EXISTS idx_giveaways_scheduled ON giveaways(starts_at) WHERE status = 'scheduled';

            CREATE TABLE IF NOT EXISTS giveaway_entries (
                giveaway_id BIGINT REFERENCES giveaways(giveaway_id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                ticket_count INT NOT NULL DEFAULT 1,
                entered_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (giveaway_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_giveaway_entries_user ON giveaway_entries(user_id);

            CREATE TABLE IF NOT EXISTS giveaway_draws (
                draw_id BIGSERIAL PRIMARY KEY,
                giveaway_id BIGINT REFERENCES giveaways(giveaway_id) ON DELETE CASCADE,
                kind VARCHAR(20) NOT NULL,
                triggered_by BIGINT,
                pool_entrants INT NOT NULL DEFAULT 0,
                pool_tickets INT NOT NULL DEFAULT 0,
                winners JSONB NOT NULL DEFAULT '[]'::jsonb,
                kept JSONB NOT NULL DEFAULT '[]'::jsonb,
                drawn_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_giveaway_draws_giveaway ON giveaway_draws(giveaway_id);

            CREATE TABLE IF NOT EXISTS ticket_configs (
                guild_id BIGINT PRIMARY KEY,
                category_id BIGINT,
                staff_role_id BIGINT,
                -- Partial upserts (update_module_config) insert only the saved columns; defaults match the tickets spec.
                embed_title TEXT NOT NULL DEFAULT 'Support',
                embed_description TEXT NOT NULL DEFAULT 'Ask a question or report a problem. You get a private thread with staff.',
                ai_enabled BOOLEAN DEFAULT TRUE,
                ai_system_prompt TEXT DEFAULT '',
                auto_close_seconds INT DEFAULT 86400,
                log_channel_id BIGINT,
                panel_channel_id BIGINT,
                panel_message_id BIGINT,
                max_open INT DEFAULT 1,
                ticket_channel_id BIGINT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                ticket_counter BIGINT NOT NULL DEFAULT 0,
                topics JSONB NOT NULL DEFAULT '[]'::jsonb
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
                last_message_at TIMESTAMPTZ DEFAULT NOW(),
                created_at TIMESTAMPTZ DEFAULT NOW(),
                closed_at TIMESTAMPTZ,
                closed_by_id BIGINT,
                CONSTRAINT tickets_status_check CHECK (status IN ('open', 'closed')),
                CONSTRAINT tickets_last_message_by_check CHECK (last_message_by IN ('user', 'staff', 'ai')),
                number BIGINT,
                topic TEXT,
                reason TEXT,
                claimed_by BIGINT,
                claimed_at TIMESTAMPTZ,
                staff_called_at TIMESTAMPTZ,
                card_message_id BIGINT
            );

            CREATE INDEX IF NOT EXISTS idx_tickets_guild_status ON tickets (guild_id, status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_tickets_guild_user_status ON tickets(guild_id, user_id, status);

            CREATE TABLE IF NOT EXISTS ticket_faqs (
                id SERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                question TEXT NOT NULL,
                answer TEXT NOT NULL,
                embedding JSONB,
                embedding_model TEXT,  -- the model that made `embedding`; NULL rows predate it (gemini-embedding-001)
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_ticket_faqs_guild ON ticket_faqs(guild_id);

            CREATE TABLE IF NOT EXISTS greetings_config (
                guild_id BIGINT PRIMARY KEY,
                join_channel_id BIGINT,
                join_enabled BOOLEAN DEFAULT FALSE,
                join_text TEXT,
                join_title TEXT,
                join_description TEXT,
                join_footer TEXT,
                join_card_enabled BOOLEAN DEFAULT TRUE,
                leave_channel_id BIGINT,
                leave_enabled BOOLEAN DEFAULT FALSE,
                leave_text TEXT,
                leave_title TEXT,
                leave_description TEXT,
                leave_footer TEXT,
                leave_card_enabled BOOLEAN DEFAULT TRUE,
                dm_enabled BOOLEAN DEFAULT FALSE,
                dm_text TEXT,
                dm_title TEXT,
                dm_description TEXT,
                dm_footer TEXT,
                dm_card_enabled BOOLEAN DEFAULT TRUE,
                auto_role_id BIGINT
            );

            CREATE TABLE IF NOT EXISTS user_inbox (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                is_read BOOLEAN NOT NULL DEFAULT FALSE,
                dedupe_key TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_user_inbox_user ON user_inbox(user_id, created_at DESC);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_user_inbox_dedupe ON user_inbox(dedupe_key) WHERE dedupe_key IS NOT NULL;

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
                status VARCHAR(20) DEFAULT 'active',
                CONSTRAINT reminders_status_check CHECK (status IN ('active', 'completed', 'canceled'))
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

            CREATE TABLE IF NOT EXISTS member_invites (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                regular INT NOT NULL DEFAULT 0,
                leaves INT NOT NULL DEFAULT 0,
                fakes INT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (guild_id, user_id)
            );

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
            CREATE UNIQUE INDEX IF NOT EXISTS idx_guild_member_count_slot ON guild_member_count_history(guild_id, recorded_at);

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
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                last_delivered_at TIMESTAMPTZ DEFAULT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_feed_subs_guild ON feed_subscriptions(guild_id);

            CREATE TABLE IF NOT EXISTS feed_seen_posts (
                feed_id INT REFERENCES feed_subscriptions(id) ON DELETE CASCADE,
                post_id VARCHAR(128) NOT NULL,
                seen_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (feed_id, post_id)
            );
            CREATE INDEX IF NOT EXISTS idx_feed_seen_posts_time ON feed_seen_posts(seen_at);

            CREATE TABLE IF NOT EXISTS starboard_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                star_emoji TEXT DEFAULT '⭐',
                threshold INT DEFAULT 3,
                ignore_channels JSONB DEFAULT '[]'::jsonb,
                allow_self_star BOOLEAN DEFAULT TRUE,
                allow_bots BOOLEAN DEFAULT FALSE,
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
            CREATE INDEX IF NOT EXISTS idx_starboard_messages_guild_stars ON starboard_messages(guild_id, star_count DESC);

            CREATE TABLE IF NOT EXISTS counting (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                current_count BIGINT NOT NULL DEFAULT 0,
                last_user_id BIGINT,
                last_message_id BIGINT,
                high_score BIGINT NOT NULL DEFAULT 0,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS afk_users (
                user_id BIGINT NOT NULL,
                guild_id BIGINT NOT NULL DEFAULT 0,
                reason TEXT DEFAULT 'Away from keyboard',
                since TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                original_nickname TEXT,
                is_global BOOLEAN NOT NULL DEFAULT TRUE,
                expires_at TIMESTAMPTZ DEFAULT NULL,
                PRIMARY KEY (user_id, guild_id)
            );
            CREATE INDEX IF NOT EXISTS idx_afk_users_expires ON afk_users(expires_at) WHERE expires_at IS NOT NULL;

            CREATE TABLE IF NOT EXISTS afk_mentions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                guild_id BIGINT NOT NULL,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                author_id BIGINT NOT NULL,
                author_name TEXT NOT NULL,
                jump_url TEXT NOT NULL,
                content_snippet TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_afk_mentions_user ON afk_mentions(user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS music_config (
                guild_id BIGINT PRIMARY KEY,
                dedicated_channel_id BIGINT DEFAULT NULL,
                last_booth_message_id BIGINT DEFAULT NULL,
                allow_global_music BOOLEAN DEFAULT TRUE,
                volume INT DEFAULT 100,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            -- Every song Dexel started playing (a looped song once). Feeds /music history (newest 200 per server
            CREATE TABLE IF NOT EXISTS music_plays (
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                played_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                track_key TEXT NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                uri TEXT NOT NULL DEFAULT '',
                artwork TEXT,
                duration_seconds INT NOT NULL DEFAULT 0,
                requested_by BIGINT
            );
            CREATE INDEX IF NOT EXISTS idx_music_plays_guild ON music_plays (guild_id, played_at DESC);  -- history, boards
            CREATE INDEX IF NOT EXISTS idx_music_plays_user ON music_plays (requested_by, played_at DESC)
                WHERE requested_by IS NOT NULL;  -- profile stats, erasure

            CREATE TABLE IF NOT EXISTS music_liked_songs (
                user_id BIGINT NOT NULL,
                track_key TEXT NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                uri TEXT NOT NULL,
                artwork TEXT,
                duration_seconds INT DEFAULT 0,
                liked_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, track_key)
            );
            CREATE INDEX IF NOT EXISTS idx_music_liked_user ON music_liked_songs (user_id, liked_at DESC);

            -- Saved playlists: personal, shareable by code (share_code), others can save them.
            CREATE TABLE IF NOT EXISTS music_playlists (
                id BIGSERIAL PRIMARY KEY,
                owner_id BIGINT NOT NULL,
                name TEXT NOT NULL,
                share_code TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL DEFAULT 'dexel',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_music_playlists_owner_name ON music_playlists (owner_id, lower(name));
            CREATE TABLE IF NOT EXISTS music_playlist_songs (
                playlist_id BIGINT NOT NULL REFERENCES music_playlists(id) ON DELETE CASCADE,
                track_key TEXT NOT NULL,
                position INT NOT NULL,
                title TEXT NOT NULL,
                author TEXT NOT NULL,
                uri TEXT NOT NULL,
                artwork TEXT,
                duration_seconds INT NOT NULL DEFAULT 0,
                added_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (playlist_id, track_key)
            );
            CREATE INDEX IF NOT EXISTS idx_music_playlist_songs_pos ON music_playlist_songs (playlist_id, position);
            CREATE TABLE IF NOT EXISTS music_saved_playlists (
                user_id BIGINT NOT NULL,
                playlist_id BIGINT NOT NULL REFERENCES music_playlists(id) ON DELETE CASCADE,
                saved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, playlist_id)
            );

            -- Live voice state (music player, /talk chat) saved so it resumes after a restart.
            CREATE TABLE IF NOT EXISTS voice_resume_state (
                guild_id BIGINT NOT NULL,
                kind TEXT NOT NULL,
                channel_id BIGINT NOT NULL,
                payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (guild_id, kind),
                CONSTRAINT voice_resume_state_kind_check CHECK (kind IN ('music', 'talk'))
            );
"""
