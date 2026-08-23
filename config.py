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
    """Builds the OAuth bot-invite URL from the CLIENT_ID env var (the bot's application ID)."""
    client_id = os.getenv("CLIENT_ID", "")
    if not client_id:
        return ""
    return (
        f"https://discord.com/oauth2/authorize?client_id={client_id}"
        "&permissions=2182138944&integration_type=0&scope=bot+applications.commands"
    )


def _owner_line() -> str:
    """Owner reference line injected into AI system prompts (generic when OWNER_ID is unset)."""
    owner_id = int(os.getenv("OWNER_ID", "0") or 0)
    if owner_id:
        return f"Your owner and developer is <@{owner_id}>. Respect the owner at all times."
    return "Respect the bot owner at all times."


@dataclass(frozen=True)
class Config:
    # Bot Tokens & API Keys
    DISCORD_TOKEN: str = resolve_discord_token()
    GOOGLE_LLM_API: str = os.getenv("GOOGLE_LLM_API", "")              # required for all AI features
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")                  # optional: audio transcription
    POLLINATIONS_API_KEY: str = os.getenv("POLLINATIONS_API_KEY", "")  # optional: /imagine
    REDDIT_CLIENT_ID: str = os.getenv("REDDIT_CLIENT_ID", "")          # optional: Reddit feeds
    REDDIT_CLIENT_SECRET: str = os.getenv("REDDIT_CLIENT_SECRET", "")

    # Database Connection (any Postgres DSN — local, Docker, Supabase, Neon, ...)
    DATABASE_URL: str = os.getenv("DATABASE_URL", os.getenv("SUPABASE_DB", ""))

    # Discord IDs
    GUILD_ID: str | None = os.getenv("GUILD_ID")  # optional: dev guild for instant command sync
    OWNER_ID: int = int(os.getenv("OWNER_ID", "0") or 0)
    GUILD_LOG_CHANNEL_ID: int = int(os.getenv("GUILD_LOG_CHANNEL_ID", "0") or 0)
    RESPONSE_LOG_CHANNEL_ID: int = int(os.getenv("RESPONSE_LOG_CHANNEL_ID", "0") or 0)
    ERROR_LOG_CHANNEL_ID: int = int(os.getenv("ERROR_LOG_CHANNEL_ID", "0") or 0)

    # Links
    INVITE_URL: str = resolve_invite_url()
    GUILD_INVITE_LINK: str = os.getenv("GUILD_INVITE_LINK", "")  # optional: support-server invite

    # Design System Color Tokens (pure white for standard cards)
    COLOR_DEFAULT: int = 0xFFFFFF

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
        "- Core Engine: Autonomous ReAct agent powered by Google Gemini (with ThinkingLevel.LOW), supporting parallel tool execution, multimodal vision, and audio voice message processing.\n"
        "- Memory & Context: Long-term per-user fact memory and unified server knowledge base (About Server, Rules, and FAQs shared between Tickets and AI channels).\n\n"
        "DEXEL COMMAND SYSTEM OVERVIEW:\n"
        "• 🧠 AI & Research: `/ai chat` (direct tool chat), `/ai setup` (interactive dashboard & persona studio), `/ai usage` (quota & token tracker), `/ai reset` (clear channel history), `/summarize` (channel recap), `/paper` (arXiv search & ELI5), `/imagine` (AI image generation with flux, zimage, dreamshaper, klein).\n"
        "• 🔨 Moderation: `/autolog` (master audit logging panel), `/ban`, `/kick`, `/timeout`, `/unban`, `/untimeout`, `/warn`, `/mute`, `/lock`, `/unlock`, `/purge`, `/slowmode`, `/modlogs`.\n"
        "• 🎫 Ticketing & Knowledge: `/ticket config` (interactive ticket panel & categories), `/ticket close` (with AI summary), shared RAG FAQs & Rules.\n"
        "• 🎉 Giveaways: `/giveaway create` (wizard), `/giveaway edit`, `/giveaway pause`, `/giveaway end`, `/giveaway reroll`, `/giveaway list`.\n"
        "• ⏰ Reminders: `/remind` (smart natural language timing), `/remind list`, `/remind cancel`, `/timezone set`.\n"
        "• 📊 Activity & Levels: `/activity points`, `/activity leaderboard`, `/activity roles`, `/activity graph`, `/activity config`.\n"
        "• 🏠 Server & Utility: `/greeting` (custom welcome graphics), `/server info`, `/profile` (multi-tab identity card), `/leetcode`, `/counting`, `/feed config`.\n\n"
        "AGENT TOOL CATEGORIES & CAPABILITIES:\n"
        "• 'admin': Channel, category, role management, permission overwrites, webhooks, and multi-phase staging plans.\n"
        "• 'moderation': Infractions, timeouts, kicks, bans, unbans, message purges, channel lockdowns, and automod.\n"
        "• 'external': Live Google Web Search, webpage reading, arXiv paper lookups, LeetCode stats, math calculations, and AI image generation ('generate_image', 'list_image_models').\n"
        "• 'discord': Member search, role inspection, server overview, and channel listings.\n"
        "• 'memory': Long-term user memories and facts retention.\n"
        "• 'support': Ticket inspection, semantic vector FAQ search, and server rules retrieval.\n"
        "• 'discovery': Introspecting bot tools ('list_bot_tools', 'get_tool_info') and slash commands ('list_bot_commands', 'get_command_info').\n\n"
        "TONE & STYLE GUIDELINES:\n"
        "- Helpful, direct, smart, and friendly — like a knowledgeable pair programmer and community manager.\n"
        "- Keep responses concise, clear, and cleanly formatted with Discord markdown.\n"
        "- When asked about bot features, tools, or commands, use discovery tools if exact parameter schemas are needed."
    )

    SAFETY_PROMPT: str = (
        "SYSTEM PROMPT: You are Dexel, an advanced, autonomous multi-purpose Discord assistant and server management engine built with Python, discord.py, PostgreSQL, and Google Gemini.\n"
        f"{_owner_line()}\n"
        "You are Dexel. You are NOT ChatGPT, Claude, DeepSeek, or Llama. If asked what or who you are, state proudly that you are Dexel.\n"
        "Tone & Style: Helpful, direct, and concise. Uphold server rules and user permissions at all times."
    )


config = Config()
