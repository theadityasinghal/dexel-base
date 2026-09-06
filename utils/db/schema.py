"""Database schema definitions and DDL migrations for Dexel bot."""

SCHEMA_SQL = """
            CREATE TABLE IF NOT EXISTS server_rules (
                guild_id BIGINT PRIMARY KEY,
                rules TEXT NOT NULL,
                updated_by BIGINT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS server_info (
                guild_id BIGINT PRIMARY KEY,
                info TEXT NOT NULL,
                updated_by BIGINT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );

            CREATE TABLE IF NOT EXISTS ai_config (
                guild_id BIGINT PRIMARY KEY,
                channel_id BIGINT,
                pre_prompt TEXT DEFAULT '',
                tools_web_search BOOLEAN DEFAULT TRUE,
                tools_admin BOOLEAN DEFAULT TRUE,
                tools_moderation BOOLEAN DEFAULT TRUE,
                tools_external BOOLEAN DEFAULT TRUE,
                vision_enabled BOOLEAN DEFAULT TRUE,
                audio_enabled BOOLEAN DEFAULT TRUE,
                allow_user_personal_providers BOOLEAN DEFAULT FALSE,
                active_provider_slot INT DEFAULT NULL,
                reply_enabled BOOLEAN DEFAULT TRUE
            );
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_web_search BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_admin BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_moderation BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS tools_external BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS vision_enabled BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS audio_enabled BOOLEAN DEFAULT TRUE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS allow_user_personal_providers BOOLEAN DEFAULT FALSE;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS active_provider_slot INT DEFAULT NULL;
            ALTER TABLE ai_config ADD COLUMN IF NOT EXISTS reply_enabled BOOLEAN DEFAULT TRUE;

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

            CREATE TABLE IF NOT EXISTS music_config (
                guild_id BIGINT PRIMARY KEY,
                dedicated_channel_id BIGINT DEFAULT NULL,
                last_booth_message_id BIGINT DEFAULT NULL,
                allow_global_music BOOLEAN DEFAULT TRUE,
                autoplay BOOLEAN DEFAULT FALSE,
                volume INT DEFAULT 80,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE music_config ADD COLUMN IF NOT EXISTS last_booth_message_id BIGINT DEFAULT NULL;

            CREATE TABLE IF NOT EXISTS music_listens (
                id BIGSERIAL PRIMARY KEY,
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                track_title TEXT NOT NULL,
                track_author TEXT NOT NULL,
                track_uri TEXT,
                duration_seconds INT DEFAULT 0,
                listened_at TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_music_listens_user ON music_listens (user_id, listened_at DESC);
            CREATE INDEX IF NOT EXISTS idx_music_listens_guild ON music_listens (guild_id, listened_at DESC);
            CREATE INDEX IF NOT EXISTS idx_music_listens_track ON music_listens (guild_id, track_title);
            CREATE INDEX IF NOT EXISTS idx_music_listens_track_global ON music_listens (track_title, track_author);

            CREATE TABLE IF NOT EXISTS music_co_listens (
                user_id BIGINT NOT NULL,
                companion_id BIGINT NOT NULL,
                listen_count INT DEFAULT 1,
                total_duration INT DEFAULT 0,
                last_listened_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (user_id, companion_id)
            );
            CREATE INDEX IF NOT EXISTS idx_music_co_listens_user ON music_co_listens (user_id, listen_count DESC);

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

            CREATE TABLE IF NOT EXISTS temp_bans (
                guild_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                unban_at TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_temp_bans_unban_at ON temp_bans (unban_at);

            CREATE TABLE IF NOT EXISTS guild_activity_settings (
                guild_id BIGINT PRIMARY KEY,
                activity_window_days INT NOT NULL DEFAULT 7,
                remove_old_roles BOOLEAN NOT NULL DEFAULT FALSE,
                notify_dm BOOLEAN NOT NULL DEFAULT TRUE,
                notify_dedicated_channel BOOLEAN NOT NULL DEFAULT FALSE,
                notify_current_channel BOOLEAN NOT NULL DEFAULT FALSE,
                dedicated_channel_id BIGINT DEFAULT NULL,
                role_gain_message TEXT NOT NULL DEFAULT '{user} reached the **{role}** activity tier with **{points}** points!'
            );
            ALTER TABLE guild_activity_settings ADD COLUMN IF NOT EXISTS notify_dm BOOLEAN NOT NULL DEFAULT TRUE;
            ALTER TABLE guild_activity_settings ADD COLUMN IF NOT EXISTS notify_dedicated_channel BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE guild_activity_settings ADD COLUMN IF NOT EXISTS notify_current_channel BOOLEAN NOT NULL DEFAULT FALSE;
            ALTER TABLE guild_activity_settings ADD COLUMN IF NOT EXISTS dedicated_channel_id BIGINT DEFAULT NULL;
            ALTER TABLE guild_activity_settings ADD COLUMN IF NOT EXISTS role_gain_message TEXT NOT NULL DEFAULT '{user} reached the **{role}** activity tier with **{points}** points!';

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
            ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS activity_notifications BOOLEAN NOT NULL DEFAULT TRUE;

            CREATE TABLE IF NOT EXISTS activity_multipliers (
                guild_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                multiplier_type VARCHAR(20) NOT NULL,
                multiplier DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                PRIMARY KEY (guild_id, target_id, multiplier_type)
            );

            CREATE INDEX IF NOT EXISTS idx_user_activity_hourly_hour ON user_activity_hourly(hour);
            CREATE INDEX IF NOT EXISTS idx_user_activity_daily_day ON user_activity_daily(day);
            CREATE INDEX IF NOT EXISTS idx_user_activity_raw_timestamp ON user_activity_raw(timestamp);
            CREATE INDEX IF NOT EXISTS idx_user_activity_raw_guild ON user_activity_raw(guild_id);

            CREATE TABLE IF NOT EXISTS user_command_stats (
                user_id BIGINT PRIMARY KEY,
                total_commands BIGINT DEFAULT 1,
                first_seen_at TIMESTAMPTZ DEFAULT NOW(),
                last_command_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE user_command_stats ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ DEFAULT NOW();
            ALTER TABLE user_command_stats ADD COLUMN IF NOT EXISTS last_command_at TIMESTAMPTZ DEFAULT NOW();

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
                color INT,
                blocked_role_id BIGINT,
                paused_at TIMESTAMPTZ,
                giveaway_type VARCHAR(30) NOT NULL DEFAULT 'standard',
                split_steal_data JSONB DEFAULT '{}'::jsonb,
                decision_deadline TIMESTAMPTZ,
                decision_duration_seconds INT DEFAULT 86400,
                created_at TIMESTAMPTZ DEFAULT NOW()
            );
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS blocked_role_id BIGINT;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS giveaway_type VARCHAR(30) NOT NULL DEFAULT 'standard';
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS split_steal_data JSONB DEFAULT '{}'::jsonb;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS decision_deadline TIMESTAMPTZ;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS decision_duration_seconds INT DEFAULT 86400;
            ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS color INT;

            CREATE TABLE IF NOT EXISTS giveaway_entries (
                giveaway_id BIGINT REFERENCES giveaways(giveaway_id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                ticket_count INT NOT NULL DEFAULT 1,
                entered_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (giveaway_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_giveaways_status_ends ON giveaways(status, ends_at);
            CREATE INDEX IF NOT EXISTS idx_giveaways_guild_status ON giveaways(guild_id, status);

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
                auto_roles JSONB DEFAULT '[]'::jsonb,
                delayed_auto_roles JSONB DEFAULT '[]'::jsonb,
                delayed_role_delay_sec INT DEFAULT 0,
                verify_gate_enabled BOOLEAN DEFAULT FALSE,
                verify_role_id BIGINT
            );
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_format VARCHAR(20) DEFAULT 'basic';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_accent_color VARCHAR(10) DEFAULT '#5865F2';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_ping_mode VARCHAR(20) DEFAULT 'outside';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS join_auto_delete_sec INT DEFAULT 0;
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_format VARCHAR(20) DEFAULT 'basic';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_accent_color VARCHAR(10) DEFAULT '#ED4245';
            ALTER TABLE greetings_config ADD COLUMN IF NOT EXISTS leave_ping_mode VARCHAR(20) DEFAULT 'none';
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
            CREATE INDEX IF NOT EXISTS idx_autolog_events_daily_guild_day ON autolog_events_daily (guild_id, day);

            CREATE TABLE IF NOT EXISTS user_inbox (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                is_read BOOLEAN NOT NULL DEFAULT FALSE
            );
            CREATE INDEX IF NOT EXISTS idx_user_inbox_user ON user_inbox(user_id, created_at DESC);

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
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS channel_id BIGINT;
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS current_count BIGINT NOT NULL DEFAULT 0;
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_user_id BIGINT;
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS last_message_id BIGINT DEFAULT NULL;
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS high_score BIGINT NOT NULL DEFAULT 0;
            ALTER TABLE counting ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
            ALTER TABLE counting ALTER COLUMN current_count TYPE BIGINT;
            ALTER TABLE counting ALTER COLUMN high_score TYPE BIGINT;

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
            CREATE INDEX IF NOT EXISTS idx_afk_users_lookup ON afk_users(user_id);
            CREATE INDEX IF NOT EXISTS idx_afk_users_guild ON afk_users(guild_id);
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

            CREATE TABLE IF NOT EXISTS afk_user_configs (
                user_id BIGINT PRIMARY KEY,
                embed_title TEXT DEFAULT NULL,
                nick_change BOOLEAN NOT NULL DEFAULT TRUE,
                notify_on_clear BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
