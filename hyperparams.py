"""
hyperparams.py — every operational knob of Dexel Base in one place.

Each constant below is read by the subsystem that enforces it, so you can tune the bot
(rate limits, quotas, limits, agent budgets) without hunting through cogs. Values apply
to everyone — Dexel Base has a single tier.

Sections:
  1. Rate limits      — sliding-window command + AI limits (utils/rate_limiter.py)
  2. AI token quotas  — daily token budgets tracked in the database (utils/ai_cache.py)
  3. Feature limits   — per-server / per-member caps (feeds, reminders, summaries)
  4. Music            — autoplay, idle stay and playlist limits (cogs/music/)
  5. Agent budgets    — ReAct loop, tool payloads and provider timeouts (utils/agent/)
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

# Max feed subscriptions per server (Reddit / YouTube / GitHub) — /feeds
FEEDS_MAX_PER_GUILD: int = 25

# Minutes between feed polls for every subscription
FEED_POLL_INTERVAL_MINUTES: int = 10

# Max active reminders per user — /remind
REMINDERS_MAX_PER_USER: int = 50

# Max messages scanned for a channel summary — /summarize
SUMMARIZE_MAX_MESSAGES: int = 500

# ───────────────────────────────── 4. Music ─────────────────────────────────

# Session autoplay keeps adding related songs for this long after it is turned on
MUSIC_AUTOPLAY_SECONDS: int = 21600

# Once nothing is playing, Dexel stays in the voice channel this long before leaving
MUSIC_STAY_SECONDS: int = 600

# Saved playlists per member, and songs per playlist — /playlist
PLAYLISTS_MAX_PER_USER: int = 25
PLAYLIST_MAX_SONGS: int = 500

# ───────────────────────────── 5. Agent budgets ─────────────────────────────

# Max ReAct iterations (LLM → tool → LLM cycles) per agent run
AGENT_MAX_ITERATIONS: int = 8

# Max sub-agent delegation iterations per run
AGENT_SUBAGENT_MAX_ITERATIONS: int = 6

# Max characters of a single tool result fed back to the LLM
# (longer payloads are truncated by the runner)
AGENT_TOOL_PAYLOAD_MAX_CHARS: int = 2500

# Max list items of a tool result fed back to the LLM
AGENT_TOOL_PAYLOAD_MAX_ITEMS: int = 30

# Seconds one model call may take before it counts as failed (a hung provider never holds a channel)
AI_CALL_TIMEOUT_SECONDS: float = 60.0

# Most model workers one turn tries before giving up
AI_MAX_WORKER_ATTEMPTS: int = 6
