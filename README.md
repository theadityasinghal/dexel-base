<div align="center">

<img src="assets/banner.png" alt="Dexel Base Banner" width="100%" />

# Dexel Base

A production-grade, multi-purpose Discord bot. Open sourced as a reference implementation of an autonomous AI agent, a self-migrating database layer, and a Discord Components V2 design system.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![discord.py 2.7](https://img.shields.io/badge/discord.py-2.7.1-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discordpy.readthedocs.io/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-14+-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Google Gemini](https://img.shields.io/badge/Google_Gemini-function_calling-4285F4?style=for-the-badge&logo=google&logoColor=white)](https://ai.google.dev/)
[![Discord Community](https://img.shields.io/badge/Discord-Community-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/7M6SEADEYQ)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

</div>

> This is the **base** edition of Dexel. Every feature here is free and self-hostable. No tiers, no external dashboard, no lock-in. Clone it, run it, learn from it, fork it.
>
> Just want Dexel in your server without hosting it? The hosted bot lives at **[dexel.tech](https://dexel.tech)** ([docs](https://dexel.tech/docs), [pricing](https://dexel.tech/pricing), [MCP](https://dexel.tech/mcp)), and you can **[add it to Discord](https://dexel.tech/invite?ref=github)** in a minute.

## What's inside

| Area | Highlights |
|---|---|
| **[Admin hub](https://dexel.tech/docs/module-dashboard)** | `/dashboard`: turn modules on and off, limit commands to channels, and edit server rules, info and the word filter. Every module has a `/<module> setup` panel with 1-click setup |
| **[AI agent & BYOK](https://dexel.tech/docs/module-ai)** | ReAct loop with a model cascade and conversation self-repair, 140+ tools, sub-agent delegation, staged action plans with approval, per-user long-term memory, vision and voice input, and members' or servers' own provider keys (OpenAI, Gemini, Groq, Grok, Anthropic, OpenRouter) |
| **[Music](https://dexel.tech/docs/module-music)** | Wavelink 3.x & Lavalink v4 booth with live controls, vote skip, loop modes, session autoplay, lyrics, history, liked songs, resume after restart, and playlists you can import from Spotify, YouTube or JioSaavn |
| **[Tickets](https://dexel.tech/docs/module-ticket)** | Numbered tickets in private threads, topics, one card per ticket that follows its state, claim/release, AI answers from a server FAQ (embeddings), staff calls, `.txt` transcripts and AI summaries on close |
| **[Giveaways](https://dexel.tech/docs/module-giveaway)** | Scheduled starts, entry rules (roles, activity points, account/server age), bonus entries, draw audit trail, pause/resume/edit/reroll, split-or-steal |
| **[Moderation](https://dexel.tech/docs/module-moderation)** | Warn/kick/ban/timeout/slowmode/nuke with history and temp bans, nickname dehoisting, and an audit log for members, messages, roles, channels, invites, voice and AutoMod |
| **[Community](https://dexel.tech/docs/module-activity)** | [Starboard](https://dexel.tech/docs/module-starboard), activity points with role tiers and graphs, [invite tracking](https://dexel.tech/docs/module-invites) with fake/left detection and invite roles, [welcome/goodbye cards](https://dexel.tech/docs/module-greetings) and a welcome DM, [counting game](https://dexel.tech/docs/module-games) |
| **[Utility](https://dexel.tech/docs/module-tools)** | [Reddit/YouTube/GitHub feeds](https://dexel.tech/docs/module-feed), [AFK](https://dexel.tech/docs/module-afk) with mention inbox, [reminders](https://dexel.tech/docs/module-reminders) with timezones, translation, channel summaries, arXiv papers, LeetCode stats, image generation, and data download/delete in `/settings` |

Every interactive surface uses **Discord Components V2** (`LayoutView` + `Container`). No legacy embed-only interfaces.

## The agent architecture

The AI subsystem is a compact agent framework:

```
utils/agent/
├── registry.py     Tool registry. @registry.register(...) decorators build
│                   Gemini FunctionDeclarations and filter tools per caller
│                   by Discord permissions, context (DM vs guild), and
│                   guild toggles
├── runner.py       The ReAct engine: LLM, then parallel tool calls
│                   (asyncio.gather), then LLM again. Includes a model
│                   cascade (gemini-3.5-flash-lite, then gemini-3.1-flash-lite,
│                   then a gemma fallback), conversation-state self-repair
│                   (_sanitize_contents), loop/stall detection, and
│                   tool-payload truncation to protect the context window
├── context.py      ToolContext: bot, guild, channel, author, db, staged
│                   actions, and attached interactive views. Passed to
│                   every tool.
└── tools/          ~20 modules registering 100+ tools (admin, moderation,
                    external/research, discord, memory, support, discovery)
```

Patterns worth stealing:

- **Staged action plans.** Destructive or multi-step tool calls (channel restructures, batch moderation) don't execute immediately. The agent stages a plan, the runner attaches a Components V2 approval view, and a human clicks **Execute**. See `BatchActionPlanView` in `moderation_tools.py` and `planning_tools.py`.
- **Sub-agent delegation.** A `delegate_to_specialist` meta-tool lets the coordinator spawn focused sub-agents (server admin, moderation, research, community, support), each with its own system prompt and restricted toolset, recursively up to a bounded depth.
- **Prompt-injection defense.** All external content (web results, scraped pages, user profiles) is wrapped in `<untrusted_*>` boundary tags with explicit handling rules injected at prompt-build time (`build_dynamic_system_prompt` in `utils/llm.py`).
- **Recovery hints.** When a tool errors, the registry appends a `recovery_hint` to the error payload so the LLM can self-correct on the next turn instead of hallucinating success.
- **Memory distillation.** After a chat goes idle, a background LLM pass distills the conversation into dated, categorized long-term memory per user (`utils/memory_manager.py`).
- **Token accounting.** Every LLM call is metered per user and per guild against the daily quotas in `hyperparams.py`, with an 80% warning card.
- **Typed failures.** Provider errors become `AIUnavailableError` with a kind (busy, timeout, quota, blocked, auth). Members see one short card per channel with back-off (`utils/ai_error_ui.py`); the raw error only goes to the owner's error log. Every provider call has a timeout.
- **Safe tools.** Tools that read messages check the caller can read that channel, URL fetchers go through an SSRF guard (`utils/network.py`), and tool calls that change something run in the model's order.

## Project structure

```
dexel-base/
├── bot.py                 Bot client: intents, asyncpg pool + reconnect supervisor, schema on
│                          startup, cog loader (walks cogs/), command and component gates,
│                          member loader, error handling, command sync
├── config.py              Frozen dataclass reading .env: tokens, IDs, prompts
├── hyperparams.py         Every tunable limit / quota / budget in one file
├── resources/
│   └── permissions.json   Who may run every command and button (utils/permissions.py)
├── lavalink/              Lavalink v4 server: docker-compose.yml & application.yml
├── cogs/
│   ├── ai/                /ai chat|config|usage, /summarize, /paper, /imagine, /transcribe,
│   │                      DM + AI-channel agent listeners
│   ├── feeds/             /feeds (Reddit, YouTube, GitHub)
│   ├── games/             /counting
│   ├── giveaways/         /giveaway (cog, panels, pure rules in logic.py)
│   ├── meta/              /dashboard, /help (generated from the command tree), /about,
│   │                      /invite, /ping, guild join/leave flows
│   ├── moderation/        /ban /kick /timeout /warn /nuke /slowmode /modlogs, /autolog, /dehoist
│   ├── music/             /play /queue /skip /music, /playlist
│   ├── server/            /activity, /greetings, /invites, /server
│   ├── starboard/         /starboard
│   ├── tickets/           /ticket
│   ├── user/              /afk, /profile, /settings
│   └── utility/           /remind, /translate, /leetcode
├── utils/
│   ├── agent/             The agent framework (see above)
│   ├── db/                asyncpg DatabaseManager with domain mixins; schema.py holds every table
│   ├── modules/           Setup-panel toolkit: ModuleSpec per module (specs/), panel pages, 1-click stages
│   ├── command_gate.py    Module catalog, commandGate (per-module/command/channel rules), component gate
│   ├── gates.py           The only writers of module on/off and command rules
│   ├── guild_registry.py  Cached configGate state per server
│   ├── permissions.py     Reads resources/permissions.json
│   ├── members.py         Background member loading and resolve_member
│   ├── ui.py, theme.py    Components V2 helpers, panel parts and module themes
│   ├── llm.py, llm_pool.py, ai_errors.py, ai_error_ui.py, ai_cache.py
│   ├── network.py         SSRF guard and safe fetch for user-supplied URLs
│   ├── crypto.py          Fernet encryption of own API keys (needs ENCRYPTION_KEY)
│   └── ...                feeds service, importers, lyrics, transcriber, image generator, etc.
├── tests/                 unittest suite (python -m unittest discover -s tests -t .)
└── assets/                Welcome-card background, canvas templates and the Inter font
```

**Database:** plain PostgreSQL via `asyncpg`, no ORM, no vendor lock-in. Any Postgres 14+ DSN works (local Docker, Supabase, Neon, Railway). Every table and index is declared in `utils/db/schema.py` and created idempotently at startup, so there is no migration script to run.

**Modules and permissions:** a module's background work (listeners, polling) runs only while it is on for that server (its *configGate*), and members can use its commands only where its *commandGate* allows. Both are set in `/dashboard`. Who may run each command or press each button comes from `resources/permissions.json`.

## hyperparams.py

All operational knobs live in [`hyperparams.py`](hyperparams.py) and are read by the code that enforces them:

- **Rate limits:** user (5 cmds/10s), server (25/10s), bot-wide AI (30/min)
- **Quotas:** per-user daily AI tokens (500k), per-server pool (1M)
- **Feature limits:** feeds per server (25, checked every 10 min), reminders per user (50), summary size
- **Music:** session autoplay length, idle stay, playlists per member and songs per playlist
- **Agent budgets:** ReAct iterations, specialist iterations, tool-payload truncation, provider timeout, workers tried per turn

Change a number, restart the bot. Done.

## Self-hosting

### 1. Prerequisites

- **Python 3.11+** (developed and tested on 3.14)
- **PostgreSQL 14+**. The quickest option is Docker:
  ```bash
  docker run -d --name dexel-db -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=dexel -p 5432:5432 postgres:16
  ```
- **Lavalink v4** (for music streaming). A ready-to-run container is included:
  ```bash
  cd lavalink && docker compose up -d && cd ..
  ```
- A **Discord application**. Create one at [discord.com/developers/applications](https://discord.com/developers/applications)

### 2. Configure the Discord application

1. Open your application's **Bot** page, click **Reset Token**, and copy the token. This is `DISCORD_TOKEN`.
2. Still on the **Bot** page, enable the **Privileged Gateway Intents** *Server Members* and *Message Content* (activity tracking, AI listeners and greetings need them). *Presence* is optional: it only feeds the status line on `/profile`, and is used only when `ENABLE_PRESENCE_INTENT=true`.
3. Copy the **Application ID** from the *General Information* page. This is `CLIENT_ID`; it powers the invite links.
4. Invite the bot with your client ID substituted:
   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_CLIENT_ID&permissions=1507402837110&integration_type=0&scope=bot+applications.commands
   ```

### 3. Configure the bot

```bash
git clone https://github.com/theadityasinghal/dexel-base.git
cd dexel-base
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# now edit .env:
#   DISCORD_TOKEN   (required)
#   DATABASE_URL    (required)  e.g. postgresql://postgres:postgres@localhost:5432/dexel
#   GOOGLE_LLM_API  (required for AI features)  https://aistudio.google.com/apikey
#   OWNER_ID        (recommended: enables owner tools and immunities)
#   CLIENT_ID       (recommended: enables invite links)
#   ENCRYPTION_KEY  (needed for own API keys; keep it secret and never change it)
```

### 4. Run

```bash
python bot.py
```

On start the bot connects to Postgres and creates every table it needs, loads all cogs from `cogs/`, and syncs its slash commands. Sync is instant to your `GUILD_ID` if set, otherwise global; a first-time global sync can take up to an hour to propagate.

Try `/help`, then `/dashboard` to turn modules on, and `/ticket setup` or `/ai config` to see the panels. Modules with background work (logging, greetings, starboard, activity, feeds, AFK, ...) start **off** in every server until an admin turns them on.

### 5. Optional keys

| Key | Unlocks |
|---|---|
| `GROQ_API_KEY` | `/transcribe` + AI voice-message understanding |
| `POLLINATIONS_API_KEY` | `/imagine` + the `generate_image` agent tool |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` | Reddit as a source in `/feeds` (YouTube & GitHub feeds need no keys) |
| `YOUTUBE_API_KEY` | Importing YouTube playlists with `/playlist import` |
| `ENCRYPTION_KEY` | Members' and servers' own AI provider keys (`/ai config`) |
| `KEENABLE_API_KEY` | Better live web search for the agent (falls back to DuckDuckGo) |

Without `GOOGLE_LLM_API` the bot still runs. Every AI surface degrades gracefully and everything else works normally.

### Troubleshooting

- **`Database connection attempt failed`:** check the DSN. Local Postgres hosts are auto-detected and skip SSL; remote hosts require TLS. On Supabase, prefer the *Connection Pooler* URI (port 6543); the direct `db.<ref>.supabase.co:5432` host is IPv6-only.
- **Commands don't appear:** without `GUILD_ID`, the first global sync can take up to an hour. For instant iteration, set `GUILD_ID` to your test server.
- **`CommandSyncFailure` at startup:** Discord caps command names at 32 chars and descriptions at 100. If you added or edited a command, check its decorators.
- **`403 Forbidden ... error log channel`:** the bot lost access to a configured log channel. Unset the corresponding `*_CHANNEL_ID` or restore its access.

### Tests

```bash
python -m unittest discover -s tests -t .
```

The suite needs no Discord token or database: it loads every cog, checks Discord's command limits, renders the panels and help pages, and covers the agent's security fixes.

## Contributing & community

Contributions are welcome! Please read our [`CONTRIBUTING.md`](CONTRIBUTING.md) guidelines and [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) before getting started. Security vulnerabilities should be reported according to [`SECURITY.md`](SECURITY.md).

For release history and version notes, see [`CHANGELOG.md`](CHANGELOG.md). For in-depth architectural conventions (cog structure, Components V2 rules, database patterns, startup gotchas), refer to [`AGENTS.md`](AGENTS.md).

Join our [Discord Community](https://discord.gg/7M6SEADEYQ) to discuss development, get help with self-hosting, or share feedback.


## License

[MIT](LICENSE), © 2026 Aditya Singhal. Dexel is open sourced in the hope that its patterns (agent orchestration, staged action plans, self-migrating SQL, and a Components V2 design system) are useful to other bot developers.
