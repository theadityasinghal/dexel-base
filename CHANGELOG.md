# Changelog

All notable changes to Dexel Base will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [2.1.0] - 2026-11-28

A refresh of every module Dexel Base already had, a security and bug-fix pass, and the shared
infrastructure the modules now run on. No new modules. This release starts from a fresh database:
there is no migration from 2.x data.

### Added
- **Admin hub and gates:** `/dashboard` turns modules on and off per server (configGate) and limits
  commands to channels (commandGate). Modules with background work start off until an admin turns them on.
- **Permissions file:** `resources/permissions.json` decides who may run every command and button.
- **Setup panels:** every module has a `/<module> setup` panel (or `/greetings`, `/autolog`, `/dehoist`,
  `/feeds`) with Settings, 1-click setup and reset.
- **Background member loading** (`utils/members.py`): fast startup, no "not a member" from a partial cache.
- **Music:** playlists (with Spotify, YouTube and JioSaavn import), liked songs, history, lyrics, vote skip,
  loop modes, session autoplay and resume after a restart.
- **Tickets:** numbered tickets in private threads, topics, claim/release, one card per ticket, `.txt`
  transcripts and AI summaries on close.
- **Giveaways:** scheduled starts, bonus entries, a draw audit trail and a Manage panel.
- **Greetings:** a welcome DM and separate title, text and footer for every card.
- **`/settings`:** download or delete everything Dexel stores about you.
- **Tests:** a `unittest` suite in `tests/` (no Discord token or database needed).

### Changed
- `/help` is generated from the live command tree, so it always matches the real commands.
- Module settings commands are `/<module> setup`; `/getstarted` is replaced by `/dashboard`.
- Buttons and text use plain unicode icons, so panels work with any bot token.
- Feeds, music, reminders and playlists have fixed limits in `hyperparams.py` (Dexel Base has one tier).
- The invite link asks for the permissions the modules need (Speak, threads, moderation, roles,
  webhooks) and never Administrator. The Presence intent is optional (`ENABLE_PRESENCE_INTENT`).

### Fixed
- **The AI agent could not run:** the runner asked the tool registry for methods that didn't exist,
  so every `/ai chat` and AI-channel turn failed. The AI config also read a missing column, and
  `/ai usage` a missing table.
- AI robustness: provider calls time out, failures show one short card instead of raw provider text,
  broken models stop being retried, image requests only go to vision models, quotas count every token,
  and tool calls that change something run in order.
- Agent tools: snowflake IDs no longer lose digits, `get_tool_info` works, AutoMod rules can be created,
  and the server's tool switches apply on every path.
- 16 commands awaited a plain method and failed (the AI and counting cogs didn't load); memory edits,
  the nuke tool, FAQ add and search, playlists, message-edit logs and the owner blacklist all crashed.
- A failed auto-unban made a temp ban permanent; ticket auto-close could delete live tickets.

### Security
- Members could have the AI grant them permissions they don't hold (for example an Administrator role),
  read channels they can't see, post through other servers' webhooks, edit Dexel's messages, or remove
  others' reactions. All of these now check the caller.
- Server-side request forgery: web page reads, emoji/sticker/sound imports, BYOK base URLs and `/play`
  links can only reach public addresses.
- Own API keys (BYOK) need `ENCRYPTION_KEY`; the fallback to the bot token or a public constant is gone.
- The join log no longer creates or reads invites to servers that add the bot.
- `/profile` no longer shows another member's AI memory; `/summarize` checks the caller can read
  the channel; blacklisted users are refused on buttons and forms too.

---

## [2.0.0] - 2026-09-06

### Added
- **Multi-Provider AI & BYOK:** Refactored `LLMHelper` and `AgentRunner` to support multi-provider routing (Google Gemini, OpenAI, Anthropic, Groq, Grok, OpenRouter, NVIDIA).
- **BYOK Key Studio:** Per-user and per-guild API key management with client-side AES-256-GCM encryption (`utils/crypto.py`).
- **Pooled LLM Key Rotation:** Added `utils/llm_pool.py` with rate-limit-aware failover across multiple Google API keys.
- **Music Subsystem:** Complete high-fidelity audio streaming powered by Wavelink 3.x and Lavalink v4 (`cogs/utility/music.py`), featuring interactive Components V2 playback controls, queue management, volume, seek, loop, and shuffle. Includes ready-to-run Lavalink server configuration in `lavalink/`.
- **AFK Subsystem:** Multi-scope AFK status (`cogs/utility/afk.py`) with automatic status clear on message return and DM inbox delivery for missed mentions.
- **Translation:** Real-time multi-language translation via `/translate` slash command and Discord context-menu user/message actions.
- **Counting Minigame UI:** Added Components V2 layout and controls for the counting math minigame (`cogs/games/counting_ui.py`).
- **Onboarding:** Added `/getstarted` interactive wizard (`cogs/meta/getstarted.py`).
- **Image Generation Templates:** Added cached template assets (`assets/templates/`) and leaderboard/rank card generators to `utils/image_generator.py`.
- **Open Source Community Health:** Added `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, PR template, and GitHub issue forms.

### Changed
- **Modular Database Refactor:** Replaced monolithic `utils/db.py` with domain-driven mixins in `utils/db/mixins/` (`Activity`, `AFK`, `AI`, `AutoLog`, `Counting`, `Feeds`, `Giveaways`, `Invites`, `Moderation`, `Music`, `Reminders`, `Server`, `Starboard`, `Tickets`).
- **Configuration & AI Caching:** Introduced `utils/config_cache.py` for TTL-based per-guild config caching and `utils/ai_cache.py` for session response caching.
- **Embedding Upgrade:** Upgraded embedding model to `gemini-embedding-001` with multi-model fallback chain.
- **UI Modernization:** Migrated giveaway announcements and control flows to Discord Components V2 Containers.
- **Catalog Maintenance:** Updated and expanded the command catalog in `cogs/meta/help.py`.

### Security
- **API Key Redaction:** Extended output sanitizers to redact all major provider API key formats (OpenAI, Anthropic, Google, Groq, OpenRouter) before sending responses.
- **Encrypted Credential Storage:** Secured user-supplied BYOK API keys in PostgreSQL using AES-GCM authenticated encryption.

---

## [1.0.0] - 2026-08-23

### Added
- **Autonomous AI Agent Framework:** ReAct loop with parallel tool execution, model cascade (`gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite` -> Gemma fallback), prompt injection boundary isolation (`<untrusted_*>` tags), and self-repairing conversation state.
- **Extensive Tool Registry:** 100+ agent tools across 7 domains (admin, automod, moderation, external research, memory, tickets, threads, voice).
- **Staged Action Plans:** Human-in-the-loop approval system (`BatchActionPlanView`) for destructive or multi-step tool calls.
- **Discord Components V2 Design System:** Full suite of V2 UI components (`LayoutView`, `Container`, `Separator`, `TextDisplay`) in `utils/ui.py`.
- **Ticketing Engine:** 7-step setup wizard, button panels, auto-close timers, and semantic RAG FAQ knowledge base using vector cosine similarity.
- **Giveaways Engine:** Multi-gate entry checks (roles, activity points, age), weighted ticket multipliers, and split-or-steal mode.
- **Moderation Suite:** Infraction tracking, temporary ban scheduler, nickname dehoisting, and master audit log with 14 raw event listeners.
- **Starboard:** Raw reaction listener, caching layer, leaderboards, and per-guild thresholds.
- **Activity & Progression:** Hourly/daily/monthly XP rollups, role reward tiers, PIL-rendered welcome/leave graphics, and matplotlib progression charts.
- **Server Utilities:** Feeds service (Reddit, YouTube, GitHub), natural-language reminders with timezone parsing, channel summaries, arXiv research, and LeetCode stats.
- **Self-Migrating Database:** Asynchronous PostgreSQL layer via `asyncpg` with automatic, idempotent table creation on startup.
- **Operational Hyperparameters:** Centralized tunable limits, rates, cadences, and quotas in `hyperparams.py`.
- **Architecture Documentation:** Initial release of `README.md` and developer notes in `AGENTS.md`.
