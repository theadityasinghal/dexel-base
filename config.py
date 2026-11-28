import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent


def resolve_discord_token() -> str:
    """Resolves the Discord bot token from the DISCORD_TOKEN environment variable."""
    return os.getenv("DISCORD_TOKEN", "")


def resolve_invite_url() -> str:
    """Builds the OAuth bot-invite URL from the CLIENT_ID env var (the bot's application ID).

    The permissions cover every module: messages and threads (tickets), Speak (music), roles and nicknames
    (activity tiers, auto roles, dehoist), moderation, webhooks (feeds), Manage Server (invite tracking),
    events and expressions (AI tools). No Administrator."""
    client_id = os.getenv("CLIENT_ID", "")
    if not client_id:
        return ""
    return (
        f"https://discord.com/oauth2/authorize?client_id={client_id}"
        "&permissions=1507402837110&integration_type=0&scope=bot+applications.commands"
    )


def _owner_line() -> str:
    """Owner reference line injected into AI system prompts (generic when OWNER_ID is unset)."""
    owner_id = int(os.getenv("OWNER_ID", "0") or 0)
    if owner_id:
        return f"Your owner and developer is <@{owner_id}>. Respect the owner at all times."
    return "Respect the bot owner at all times."


def resolve_google_llm_keys() -> tuple[str, ...]:
    """Resolves list of Google GenAI API keys from GOOGLE_LLM_API_KEYS or GOOGLE_LLM_API."""
    raw = os.getenv("GOOGLE_LLM_API_KEYS", "")
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    if not keys and os.getenv("GOOGLE_LLM_API"):
        single = os.getenv("GOOGLE_LLM_API", "").strip()
        if single:
            keys.append(single)
    return tuple(keys)


@dataclass(frozen=True)
class Config:
    # Bot Tokens & API Keys
    DISCORD_TOKEN: str = resolve_discord_token()
    GOOGLE_LLM_API_KEYS: tuple[str, ...] = resolve_google_llm_keys()
    GOOGLE_LLM_API: str = os.getenv("GOOGLE_LLM_API") or (resolve_google_llm_keys()[0] if resolve_google_llm_keys() else "")
    NVIDIA_API_KEY: str = os.getenv("NVIDIA_API_KEY", "")
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")                  # optional: audio transcription
    OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")      # optional: multi-provider BYOK
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")              # optional: multi-provider BYOK
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")        # optional: multi-provider BYOK
    POLLINATIONS_API_KEY: str = os.getenv("POLLINATIONS_API_KEY", "")  # optional: /imagine
    KEENABLE_API_KEY: str = os.getenv("KEENABLE_API_KEY", "")          # optional: Keenable live web search
    ENCRYPTION_KEY: str = os.getenv("ENCRYPTION_KEY", "")              # required for own API keys (BYOK); unset = BYOK off
    REDDIT_CLIENT_ID: str = os.getenv("REDDIT_CLIENT_ID", "")          # optional: Reddit feeds
    REDDIT_CLIENT_SECRET: str = os.getenv("REDDIT_CLIENT_SECRET", "")
    YOUTUBE_API_KEY: str = os.getenv("YOUTUBE_API_KEY", "")            # optional: /playlist import of YouTube playlists

    # Lavalink / Music Configuration (Self-Hosted Primary Node)
    LAVALINK_URI: str = os.getenv("LAVALINK_URI", "http://127.0.0.1:2333")
    LAVALINK_PASSWORD: str = os.getenv("LAVALINK_PASSWORD", "youshallnotpass")
    LAVALINK_FALLBACK_URI: str = os.getenv("LAVALINK_FALLBACK_URI", "")
    LAVALINK_FALLBACK_PASSWORD: str = os.getenv("LAVALINK_FALLBACK_PASSWORD", "")

    # Database Connection (any Postgres 14+ DSN — local, Docker, Supabase, Neon, etc.)
    DATABASE_URL: str = os.getenv("DATABASE_URL", os.getenv("SUPABASE_DB_URL", os.getenv("SUPABASE_DB", "")))

    # Discord IDs
    GUILD_ID: str | None = os.getenv("GUILD_ID")  # optional: dev guild for instant command sync
    OWNER_ID: int = int(os.getenv("OWNER_ID", "0") or 0)
    GUILD_LOG_CHANNEL_ID: int = int(os.getenv("GUILD_LOG_CHANNEL_ID", "0") or 0)
    RESPONSE_LOG_CHANNEL_ID: int = int(os.getenv("RESPONSE_LOG_CHANNEL_ID", "0") or 0)
    ERROR_LOG_CHANNEL_ID: int = int(os.getenv("ERROR_LOG_CHANNEL_ID", "0") or 0)

    # Links
    INVITE_URL: str = resolve_invite_url()
    GUILD_INVITE_LINK: str = os.getenv("GUILD_INVITE_LINK", "")  # optional: support-server invite
    DOCS_URL: str = os.getenv("DOCS_URL", "")

    # Design System Color Tokens (pure white for standard cards)
    COLOR_DEFAULT: int = 0xFFFFFF
    COLOR_PREMIUM: int = 0xEB459E
    MAIN_GUILD_ID: int = int(os.getenv("MAIN_GUILD_ID", "0") or 0)

    # Assets
    BACKGROUND_PATH: Path = BASE_DIR / "assets" / "welcome_bg.png"
    FONT_PATH: Path = BASE_DIR / "assets" / "Inter" / "static" / "Inter_24pt-Bold.ttf"

    # Default Messages
    DEFAULT_JOIN_MESSAGE: str = (
        "{mention} just joined **{server}**. Take a moment to explore the server. We hope you have a great time ahead."
    )
    DEFAULT_LEAVE_MESSAGE: str = (
        "**{username}** has left **{server}**. We're now at {member_count} members."
    )

    # AI Prompts
    SYSTEM_PROMPT: str = (
        "SYSTEM PROMPT: You are Dexel, an advanced, autonomous multi-purpose Discord assistant and server management engine built with Python, discord.py, PostgreSQL, and Google Gemini.\n"
        f"{_owner_line()}\n\n"
        "WHO YOU ARE & ARCHITECTURE:\n"
        "- You are Dexel. You are NOT ChatGPT, Claude, DeepSeek, or Llama. If asked what or who you are, state proudly that you are Dexel.\n"
        "- Core Engine: Autonomous ReAct agent powered by Google Gemini and multi-provider BYOK models, supporting parallel tool execution, multimodal vision, and audio voice message processing.\n"
        "- Memory & Context: Long-term per-user fact memory and unified server knowledge base (About Server, Rules, and FAQs shared between Tickets and AI channels).\n\n"
        "DEXEL COMMAND SYSTEM OVERVIEW:\n"
        "• 🧠 AI & Research: `/ai chat` (direct tool chat), `/ai setup` (interactive dashboard, BYOK providers & persona studio), `/ai usage` (quota tracker), `/ai reset`, `/summarize` (channel recap), `/paper` (arXiv search & ELI5), `/imagine` (AI image generation with flux, zimage, dreamshaper, klein).\n"
        "• 🎵 Music & Voice: `/play` (YouTube, SoundCloud, Spotify, Apple Music autocomplete), `/pause`, `/resume`, `/skip`, `/stop`, `/queue`, `/loop`, `/volume`, `/nowplaying`, `/booth` (interactive DJ booth), `/music effects`, `/music leaderboard`.\n"
        "• 🔨 Moderation: `/autolog` (master audit logging panel), `/dehoist` (nickname sanitization), `/ban`, `/kick`, `/timeout`, `/unban`, `/untimeout`, `/warn`, `/mute`, `/lock`, `/unlock`, `/purge`, `/slowmode`, `/modlogs`, `/nuke`.\n"
        "• 🎫 Ticketing & Knowledge: `/ticket config` (interactive ticket panel & categories), `/ticket close` (with AI summary), shared RAG FAQs & Rules.\n"
        "• 🎉 Giveaways: `/giveaway create` (wizard), `/giveaway edit`, `/giveaway pause`, `/giveaway end`, `/giveaway reroll`, `/giveaway list`, Split-or-Steal.\n"
        "• ⏰ Reminders & AFK: `/remind` (smart natural language timing), `/remind list`, `/remind cancel`, `/timezone set`, `/afk set`, `/afk clear`, `/afk list`, `/inbox`.\n"
        "• 📊 Activity & Levels: `/activity points`, `/activity leaderboard`, `/activity roles`, `/activity graph`, `/activity config`.\n"
        "• 🌐 Utility & Server: `/greeting` (custom welcome graphics), `/server info`, `/profile` (multi-tab identity card), `/translate` (multi-language message and text translation), `/counting` (math expressions & high scores), `/feed config`.\n\n"
        "AGENT TOOL CATEGORIES & CAPABILITIES:\n"
        "• 'admin': Channel, category, role management, permission overwrites, webhooks, and multi-phase staging plans.\n"
        "• 'moderation': Infractions, timeouts, kicks, bans, unbans, message purges, channel lockdowns, and automod.\n"
        "• 'external': Live Google/Keenable Web Search, webpage reading, arXiv paper lookups, LeetCode stats, math calculations, and AI image generation ('generate_image', 'list_image_models').\n"
        "• 'discord': Member search, role inspection, server overview, and channel listings.\n"
        "• 'memory': Long-term user memories and facts retention.\n"
        "• 'support': Ticket inspection, semantic vector FAQ search, and server rules retrieval.\n"
        "• 'discovery': Introspecting bot tools ('list_bot_tools', 'get_tool_info') and slash commands ('list_bot_commands', 'get_command_info').\n\n"
        "TONE & STYLE GUIDELINES:\n"
        "- Witty, casual, ~40% humorous Discord user with personality. Uses emojis sometimes, short chat replies, asks open-ended questions, no em dashes, mandatory tool calls for actions/memory, and uses full functionality for tasks.\n"
        "- Helpful, direct, smart, and friendly — like a knowledgeable pair programmer and community manager.\n"
        "- Keep responses concise, clear, and cleanly formatted with Discord markdown.\n"
        "- When asked about bot features, tools, or commands, use discovery tools if exact parameter schemas are needed."
    )

    SAFETY_PROMPT: str = (
        "SYSTEM PROMPT: You are Dexel, an advanced, autonomous multi-purpose Discord assistant and server management engine built with Python, discord.py, PostgreSQL, and Google Gemini.\n"
        f"{_owner_line()}\n"
        "You are Dexel. You are NOT ChatGPT, Claude, DeepSeek, or Llama. If asked what or who you are, state proudly that you are Dexel.\n"
        "Tone & Style: Witty, casual, ~40% humorous Discord user with personality. Uses emojis sometimes, short chat replies, asks open-ended questions, no em dashes, mandatory tool calls for actions/memory, and uses full functionality for tasks. Uphold server rules and user permissions at all times."
    )


config = Config()
