"""
hyperparams.py — every operational knob of Dexel in one place.

Each constant below is wired into the subsystem that enforces it, so you can
fine-tune the bot's behavior (rate limits, quotas, cadences, agent budgets)
without hunting through cogs and utilities. Values here apply uniformly to
everyone — Dexel has a single tier.

Sections:
  1. Rate limits        — sliding-window command + AI limits (utils/rate_limiter.py)
  2. AI token quotas    — daily token budgets tracked in database
  3. Feature limits     — per-guild / per-user caps in cogs
  4. Music subsystem    — playback, queue, and node limits (cogs/utility/music.py)
  5. AFK subsystem      — status and mention storage bounds (cogs/utility/afk.py)
  6. Counting subsystem — game bounds and eval limits (cogs/games/counting.py)
  7. Translation        — request size bounds (cogs/utility/translate.py)
  8. Loop cadences      — background task intervals (tasks.loop)
  9. Agent budgets      — ReAct loop + chat history bounds (utils/agent/)
 10. Canvas & Rendering — Pillow dimensions and cache bounds (utils/image_generator.py)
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

# Max custom Bring-Your-Own-Key provider slots per guild and per user
AI_MAX_PROVIDER_SLOTS: int = 5

# AI cache TTL in seconds (for server context, rules, FAQs)
AI_GUILD_CONFIG_CACHE_TTL: float = 3600.0

# Max characters stored per-user in long-term memory
AI_USER_MEMORY_MAX_CHARS: int = 2000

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

# ───────────────────────────── 4. Music subsystem ───────────────────────────

# Default player volume percentage on track start
MUSIC_DEFAULT_VOLUME: int = 80

# Maximum allowed player volume percentage
MUSIC_MAX_VOLUME: int = 150

# Maximum tracks retained in a guild's playback queue
MUSIC_MAX_QUEUE_SIZE: int = 500

# Maximum results returned for search autocomplete
MUSIC_AUTOCOMPLETE_MAX_RESULTS: int = 10

# Seconds of voice inactivity before the player auto-disconnects
MUSIC_IDLE_DISCONNECT_SECONDS: int = 300

# Session autoplay keeps adding related songs for this long after it is turned on
MUSIC_AUTOPLAY_SECONDS: int = 21600

# Once nothing is playing, Dexel stays in the voice channel this long before leaving
MUSIC_STAY_SECONDS: int = 600

# Saved playlists per member, and songs per playlist — /playlist
PLAYLISTS_MAX_PER_USER: int = 25
PLAYLIST_MAX_SONGS: int = 500

# Page size for music leaderboards and queue views
MUSIC_LEADERBOARD_PAGE_SIZE: int = 10

# ────────────────────────────── 5. AFK subsystem ────────────────────────────

# Maximum allowed AFK duration in days
AFK_MAX_DURATION_DAYS: int = 30

# Maximum offline mentions cached per AFK user
AFK_MAX_MENTIONS_STORED: int = 50

# Number of mentions displayed per page in /inbox
AFK_INBOX_PAGE_SIZE: int = 5

# ─────────────────────────── 6. Counting subsystem ──────────────────────────

# Maximum allowed count number
COUNTING_MAX_COUNT: int = 1_000_000_000

# Maximum seconds allowed to evaluate a safe mathematical expression
COUNTING_EVAL_TIMEOUT_SECONDS: float = 2.0

# ───────────────────────────── 7. Translation ───────────────────────────────

# Maximum allowed characters for a single translation request
TRANSLATE_MAX_CHARS: int = 3000

# ───────────────────────────── 8. Loop cadences ─────────────────────────────

# Giveaway expiry / Split-or-Steal deadline check loop
GIVEAWAY_LOOP_SECONDS: int = 15

# Reminder due-date dispatch loop
REMINDER_LOOP_SECONDS: int = 10

# Ticket inactivity auto-close check loop
TICKET_AUTO_CLOSE_LOOP_MINUTES: int = 1

# Expired AFK status cleanup loop interval in minutes
AFK_CLEANUP_LOOP_MINUTES: int = 30

# Starboard config cache TTL in seconds
STARBOARD_CONFIG_CACHE_TTL: float = 300.0

# ───────────────────────────── 9. Agent budgets ─────────────────────────────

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

# Seconds one model call may take before it counts as failed (a hung provider never holds a channel)
AI_CALL_TIMEOUT_SECONDS: float = 60.0

# Most model workers one turn tries before giving up
AI_MAX_WORKER_ATTEMPTS: int = 6

# ──────────────────────────── 10. Canvas & Rendering ────────────────────────

# Rank card banner canvas dimensions
CANVAS_RANK_WIDTH: int = 1000
CANVAS_RANK_HEIGHT: int = 320

# Levelup announcement banner canvas dimensions
CANVAS_LEVELUP_WIDTH: int = 800
CANVAS_LEVELUP_HEIGHT: int = 240

# Leaderboard banner canvas dimensions
CANVAS_LEADERBOARD_WIDTH: int = 1200
CANVAS_LEADERBOARD_HEIGHT: int = 800

# Music profile banner canvas dimensions
CANVAS_MUSIC_WIDTH: int = 1000
CANVAS_MUSIC_HEIGHT: int = 400
