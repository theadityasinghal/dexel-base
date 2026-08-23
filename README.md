<div align="center">

# 🤖 Dexel — Base

**A production-grade, multi-purpose Discord bot — open-sourced as a reference implementation of a real autonomous AI agent, self-migrating database layer, and modern Discord Components V2 design system.**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![discord.py 2.7](https://img.shields.io/badge/discord.py-2.7.1-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discordpy.readthedocs.io/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-14+-4169E1?style=for-the-badge&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Google Gemini](https://img.shields.io/badge/Google_Gemini-function_calling-4285F4?style=for-the-badge&logo=google&logoColor=white)](https://ai.google.dev/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

</div>

> This is the **base** edition of Dexel. Every feature here is free and self-hostable — no tiers, no external dashboard, no lock-in. Clone it, run it, learn from it, fork it.

---

## ✨ What's inside

| Area | Highlights |
|---|---|
| 🧠 **AI agent orchestration** | ReAct agent loop with parallel tool execution, model cascade & conversation self-repair, 100+ tools across 7 categories, sub-agent delegation, staged action plans with Discord approval flows, per-user long-term memory, vision & voice input |
| 🎫 **Ticketing** | 7-step setup wizard, button panels, AI-answered tickets with a semantic FAQ knowledge base (RAG via embeddings + cosine similarity), staff escalation, auto-close timers, AI-generated resolution summaries |
| 🎉 **Giveaways** | Wizard-driven creation, entry gates (roles, activity points, account/server age), weighted ticket multipliers, pause/resume/edit/reroll, and a Split-or-Steal game-theory mode |
| 🔨 **Moderation** | Warn/kick/ban/timeout/purge/lock/slowmode with infraction history, temp-ban scheduler, nickname dehoisting, and a master audit-log system (14 raw listeners → deduplicated interactive log cards) |
| ⭐ **Starboard** | Raw-reaction listeners, config dashboard, leaderboards, per-guild thresholds & emoji |
| 📊 **Activity & levels** | Hourly/daily/monthly XP rollups, per-channel/role multipliers, role tiers with DM notifications, matplotlib progression graphs |
| 🏠 **Server & utility** | PIL-rendered welcome/leave graphics, invite tracking with anti-fake + growth graphs, Reddit/YouTube/GitHub feeds, natural-language reminders with timezones, channel summaries, arXiv research, LeetCode stats, counting game, AI image generation |

Every interactive surface uses **Discord Components V2** (`LayoutView` + `Container`) — no legacy embed-only interfaces.

---

## 🧠 The agent architecture (the interesting part)

The AI subsystem is a compact but production-hardened agent framework:

```
utils/agent/
├── registry.py     Tool registry: @registry.register(...) decorators build Gemini
│                   FunctionDeclarations; filters tools per-caller by Discord
│                   permissions, context (DM vs guild), and guild toggles
├── runner.py       The ReAct engine: LLM → parallel tool calls (asyncio.gather)
│                   → LLM, with a model cascade (gemini-3.5-flash-lite →
│                   gemini-3.1-flash-lite → gemma fallback), conversation-state
│                   self-repair (_sanitize_contents), loop/stall detection, and
│                   tool-payload truncation to protect the context window
├── context.py      ToolContext: bot, guild, channel, author, db, staged actions,
│                   and attached interactive views — passed to every tool
└── tools/          ~20 modules registering 100+ tools (admin, moderation,
                    external/research, discord, memory, support, discovery)
```

Patterns worth stealing:

- **Staged action plans** — destructive or multi-step tool calls (channel restructures, batch moderation) don't execute immediately. The agent stages a plan, the runner attaches a Components V2 approval view, and a human clicks **Execute**. See `BatchActionPlanView` in `moderation_tools.py` and `planning_tools.py`.
- **Sub-agent delegation** — a `delegate_to_specialist` meta-tool lets the general coordinator spawn focused sub-agents (server admin, moderation, research, community, support), each with its own system prompt and restricted toolset, recursively up to a bounded depth.
- **Prompt-injection defense** — all external content (web results, scraped pages, user profiles) is wrapped in `<untrusted_*>` boundary tags with explicit handling rules injected at prompt-build time (`utils/llm.py: build_dynamic_system_prompt`).
- **Recovery hints** — when a tool errors, the registry appends a `recovery_hint` to the error payload so the LLM can self-correct on the next turn instead of hallucinating success.
- **Memory distillation** — after a chat goes idle, the conversation is distilled into dated, categorized long-term memory per user by a background LLM pass (`utils/memory_manager.py`).
- **Token accounting** — every LLM call is metered per user and per guild against the daily quotas in `hyperparams.py`, with 80% warning cards.

---

## 🏗️ Project structure

```
dexel-base/
├── bot.py                 Bot client: intents, asyncpg pool, self-migration,
│                          dynamic cog loader (walks cogs/), global rate-limit
│                          check, global error handling, command sync
├── config.py              Frozen dataclass reading .env — tokens, IDs, prompts
├── hyperparams.py         Every tunable limit / cadence / budget in one file
├── cogs/
│   ├── ai/                /ai chat|setup|usage|reset, /summarize, /paper,
│   │                      DM + bound-channel agent listeners, quota UIs
│   ├── games/             Counting channel game
│   ├── meta/              /help (hand-crafted catalog), /about, /invite, /ping,
│   │                      guild join/leave onboarding flows
│   ├── moderation/        Infractions, temp bans, dehoist, audit-log autolog
│   ├── server/            Activity & levels, greetings graphics, invites,
│   │                      /server info + rules import
│   └── utility/           Tickets, giveaways, starboard, feeds, reminders,
│                          imagine, transcribe, profile, settings, leetcode
├── utils/
│   ├── agent/             The agent framework (see above)
│   ├── db.py              DatabaseManager over asyncpg: ~150 methods,
│   │                      create_tables() self-migration for 30+ tables
│   ├── ui.py              Components V2 design system (cards, paginators,
│   │                      confirmations, welcome views)
│   ├── llm.py             LLMHelper, personas, embeddings, dynamic prompts
│   ├── rate_limiter.py    Sliding windows (user/guild/AI-global), blacklists
│   ├── error_logger.py    Discord error-channel sink + logging handler
│   └── ...                activity cache, feeds service, image generator,
│                          transcriber, time parser, invite graph, etc.
└── assets/                Welcome-card background + Inter font
```

**Database:** plain PostgreSQL via `asyncpg` — no ORM, no vendor lock-in. Any Postgres 14+ DSN works (local Docker, Supabase, Neon, Railway…). All tables and indexes are created idempotently at startup (`CREATE TABLE IF NOT EXISTS` inside `DatabaseManager.create_tables()`), so there is no migration script to run — ever.

---

## 🎛️ hyperparams.py — tune everything in one place

All operational knobs live in [`hyperparams.py`](hyperparams.py) and are wired into the code that enforces them:

- **Rate limits** — user (5 cmds/10s), guild (25/10s), bot-wide AI (30/min)
- **Quotas** — per-user daily AI tokens (500k), per-guild pool (1M)
- **Feature limits** — feeds per guild (25), reminders per user (50), ticket FAQs (10)
- **Cadences** — giveaway check loop (15s), reminder dispatch (10s), ticket auto-close (1 min)
- **Agent budgets** — max ReAct iterations (8), sub-agent depth (6), tool-payload truncation, chat-history turns

Change a number, restart the bot — done.

---

## 🚀 Self-hosting, end to end

### 1. Prerequisites

- **Python 3.11+** (developed and tested on 3.14)
- **PostgreSQL 14+** — the quickest option is Docker:
  ```bash
  docker run -d --name dexel-db -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=dexel -p 5432:5432 postgres:16
  ```
- A **Discord application** — create one at [discord.com/developers/applications](https://discord.com/developers/applications)

### 2. Configure the Discord application

1. In your application → **Bot**: click **Reset Token** and copy it (this is `DISCORD_TOKEN`).
2. Still under **Bot**, enable the three **Privileged Gateway Intents**: *Server Members*, *Message Content*, and *Presence* — activity tracking, AI listeners, and onboarding all need them.
3. Copy the **Application ID** from the *General Information* page (this is `CLIENT_ID`; it powers the invite links).
4. Invite the bot to your server by visiting, with your client ID substituted:
   ```
   https://discord.com/oauth2/authorize?client_id=YOUR_CLIENT_ID&permissions=2182138944&integration_type=0&scope=bot+applications.commands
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
#   OWNER_ID        (recommended — enables owner tools and immunities)
#   CLIENT_ID       (recommended — enables invite links)
```

### 4. Run

```bash
python bot.py
```

On start the bot will: connect to Postgres and create every table it needs, load all cogs from `cogs/`, and sync its slash commands (instantly to your `GUILD_ID` if set; globally otherwise — a first-time global sync can take up to an hour to propagate).

Try `/help`, then `/ticket config` or `/ai setup` to see the interactive dashboards.

### 5. Optional keys → optional features

| Key | Unlocks |
|---|---|
| `GROQ_API_KEY` | `/transcribe` + AI voice-message understanding |
| `POLLINATIONS_API_KEY` | `/imagine` + the `generate_image` agent tool |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` | Reddit as a source in `/feed config` (YouTube & GitHub feeds need no keys) |

Without `GOOGLE_LLM_API` the bot still runs — every AI surface degrades gracefully and everything else works normally.

### Troubleshooting

- **`Database connection attempt failed`** — check the DSN. Local Postgres hosts are auto-detected and skip SSL; remote hosts require TLS. Supabase users: prefer the *Connection Pooler* URI (port 6543); the direct `db.<ref>.supabase.co:5432` host is IPv6-only.
- **Commands don't appear** — without `GUILD_ID`, the first global sync can take up to an hour. For instant iteration, set `GUILD_ID` to your test server.
- **`CommandSyncFailure` at startup** — Discord caps command names at 32 chars and descriptions at 100; if you added or edited a command, check its decorators.
- **`403 Forbidden ... error log channel`** — the bot lost access to a configured log channel; unset the corresponding `*_CHANNEL_ID` or restore its access.

---

## 🤝 Contributing & conventions

See [`AGENTS.md`](AGENTS.md) for the working conventions (cog structure, Components V2 rules, database patterns, startup gotchas) — written for AI coding agents and humans alike. There is no formal test suite; the minimum verification bar for any change is `python3 -m py_compile` on touched files plus a startup simulation (load every cog into a throwaway `commands.Bot` and walk the command tree).

## 📄 License

[MIT](LICENSE) — © 2026 Aditya Singhal. Dexel is open-sourced in the hope that its patterns — agent orchestration, staged action plans, self-migrating SQL, and a Components V2 design system — are useful to other bot developers.
