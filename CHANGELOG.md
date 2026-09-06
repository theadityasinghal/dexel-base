# Changelog

All notable changes to Dexel Base will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
