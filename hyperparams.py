"""
hyperparams.py — every operational knob of Dexel in one place.

Each constant below is wired into the subsystem that enforces it, so you can
fine-tune the bot's behavior (rate limits, quotas, cadences, agent budgets)
without hunting through cogs and utilities. Values here apply uniformly to
everyone — Dexel has a single tier.

Sections:
  1. Rate limits        — sliding-window command + AI limits (utils/rate_limiter.py)
  2. AI token quotas    — daily token budgets tracked in utils/db.py
  3. Feature limits     — per-guild / per-user caps in cogs
  4. Loop cadences      — background task intervals (tasks.loop)
  5. Agent budgets      — ReAct loop + chat history bounds (utils/agent/)
"""

# ────────────────────────────── 1. Rate limits ──────────────────────────────

# Max slash commands per user within the sliding window (bot-wide, all commands)
USER_COMMANDS_PER_WINDOW: int = 5
USER_WINDOW_SECONDS: float = 10.0

# Max slash commands per guild within the sliding window
GUILD_COMMANDS_PER_WINDOW: int = 25
GUILD_WINDOW_SECONDS: float = 10.0

# Bot-wide AI request limiter — applies to /ai, /imagine, /summarize, /paper
# and every other LLM-backed interaction (owner is exempt)
AI_REQUESTS_PER_MINUTE: int = 30

# ───────────────────────────── 2. AI token quotas ───────────────────────────

# Per-user daily Gemini token budget (resets at 00:00 UTC). Usage is tracked
# in the user_token_usage table; the 80% warning embed uses this limit.
USER_DAILY_TOKEN_LIMIT: int = 500_000

# Shared per-guild daily pool for AI channels & agentic tickets
# (guild_token_usage table). Independent of the per-user budget.
GUILD_DAILY_TOKEN_LIMIT: int = 1_000_000

# ───────────────────────────── 3. Feature limits ────────────────────────────

# Max feed subscriptions per guild (Reddit / YouTube / GitHub) — /feed config
FEEDS_MAX_PER_GUILD: int = 25

# Minutes between feed polls for every subscription
FEED_POLL_INTERVAL_MINUTES: int = 10

# Max active reminders per user — /remind
REMINDERS_MAX_PER_USER: int = 50

# Max FAQ entries in the ticket knowledge base — ticket FAQ dashboard
TICKET_MAX_FAQS: int = 10

# Default seconds of inactivity before an AI-handled ticket auto-closes
# (configurable per guild in the ticket wizard)
TICKET_DEFAULT_AUTO_CLOSE_SECONDS: int = 300

# Max messages scanned for a channel summary — /summarize
SUMMARIZE_MAX_MESSAGES: int = 500

# ───────────────────────────── 4. Loop cadences ─────────────────────────────

# Giveaway expiry / Split-or-Steal deadline check loop
GIVEAWAY_LOOP_SECONDS: int = 15

# Reminder due-date dispatch loop
REMINDER_LOOP_SECONDS: int = 10

# Ticket inactivity auto-close check loop
TICKET_AUTO_CLOSE_LOOP_MINUTES: int = 1

# ───────────────────────────── 5. Agent budgets ─────────────────────────────

# Max ReAct iterations (LLM → tool → LLM cycles) per agent run
AGENT_MAX_ITERATIONS: int = 8

# Max sub-agent delegation iterations per run
AGENT_SUBAGENT_MAX_ITERATIONS: int = 6

# Retained chat turns per channel for conversational memory
AGENT_CHAT_HISTORY_TURNS: int = 20

# Max characters of a single tool result fed back to the LLM
# (longer payloads are truncated by the runner)
AGENT_TOOL_PAYLOAD_MAX_CHARS: int = 2500

# Max list items of a tool result fed back to the LLM
AGENT_TOOL_PAYLOAD_MAX_ITEMS: int = 30
