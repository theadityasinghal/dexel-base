from typing import Dict, Tuple, Optional
import discord
from discord import app_commands
from discord.ext import commands
from config import config
from utils.rate_limiter import command_cooldown
from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT, create_card, COLOR_DEFAULT

COMMANDS: Dict[str, dict] = {
    # --- Moderation ---
    "dehoist": {
        "category": "Moderation",
        "name": "/dehoist",
        "description": (
            "Open the interactive Components V2 Dehoist Control Center to manage server-wide nickname sanitization, "
            "run non-destructive scans, execute safe batch dehoists, and configure real-time auto-dehoist automation."
        ),
        "usage": "/dehoist",
        "parameters": [],
        "subcommands": None,
        "permissions": "Manage Nicknames",
        "notes": "Includes an interactive control center with scan audit, batch dehoist, custom characters, and exempt roles.",
    },
    "nuke": {
        "category": "Moderation",
        "name": "/nuke",
        "description": (
            "Completely reset and clean a channel by cloning its exact settings, permissions, topic, and category, and deleting the original channel to wipe all messages."
        ),
        "usage": "/nuke [channel] [reason] [preserve_pins]",
        "parameters": [
            ("`channel`", "Optional", "Target text channel to nuke. Defaults to current channel."),
            ("`reason`", "Optional", "Reason for nuking the channel."),
            ("`preserve_pins`", "Optional", "Whether to preserve and repost pinned messages in the fresh channel (default: False)."),
        ],
        "subcommands": None,
        "permissions": "Manage Channels",
        "notes": "Includes interactive confirmation safeguard to prevent accidental channel deletion.",
    },
    "slowmode": {
        "category": "Moderation",
        "name": "/slowmode",
        "description": (
            "View or set the slowmode for a channel. "
            "Supports human-readable durations like `30s`, `5m`, `1h`. "
            "Can auto-remove after a set time via a background task."
        ),
        "usage": "/slowmode [seconds] [channel] [remove_after]",
        "parameters": [
            ("`seconds`", "Optional", "Duration string (`30s`, `5m`, `1h`). If omitted, shows current slowmode."),
            ("`channel`", "Optional", "Target channel. Defaults to the current channel."),
            ("`remove_after`", "Optional", "Auto-removes the slowmode after this duration."),
        ],
        "subcommands": None,
        "permissions": "Manage Channels",
        "notes": "Action logged to Discord audit logs.",
    },
    "ban": {
        "category": "Moderation",
        "name": "/ban",
        "description": "Ban a user from the server with optional tempban duration and message deletion.",
        "usage": "/ban <user> [reason] [duration] [delete_message_days]",
        "parameters": [
            ("`user`", "Required", "User/Member to ban."),
            ("`reason`", "Optional", "Reason for the ban."),
            ("`duration`", "Optional", "Tempban duration (e.g., `7d`, `24h`). Auto-unbans when expired."),
            ("`delete_message_days`", "Optional", "Days of past messages to delete (0 to 7)."),
        ],
        "subcommands": None,
        "permissions": "Ban Members",
        "notes": "Logged in server modlogs database.",
    },
    "kick": {
        "category": "Moderation",
        "name": "/kick",
        "description": "Kick a member from the server with optional recent message purge.",
        "usage": "/kick <user> [reason] [delete_message_seconds]",
        "parameters": [
            ("`user`", "Required", "Member to kick."),
            ("`reason`", "Optional", "Reason for kicking."),
            ("`delete_message_seconds`", "Optional", "Purge member messages sent within last X seconds."),
        ],
        "subcommands": None,
        "permissions": "Kick Members",
        "notes": "Action recorded in modlogs.",
    },
    "timeout": {
        "category": "Moderation",
        "name": "/timeout",
        "description": "Timeout a member for a specified duration or remove an active timeout.",
        "usage": "/timeout <user> [duration] [reason]",
        "parameters": [
            ("`user`", "Required", "Target member."),
            ("`duration`", "Optional", "Duration string (`10m`, `2h`, `1d`). If omitted, removes timeout."),
            ("`reason`", "Optional", "Reason for timeout action."),
        ],
        "subcommands": None,
        "permissions": "Moderate Members",
        "notes": "Uses Discord native member timeout API.",
    },
    "unban": {
        "category": "Moderation",
        "name": "/unban",
        "description": "Unban a user from the server using their username or ID.",
        "usage": "/unban <user> [reason]",
        "parameters": [
            ("`user`", "Required", "Banned user tag/ID to unban."),
            ("`reason`", "Optional", "Reason for unbanning."),
        ],
        "subcommands": None,
        "permissions": "Ban Members",
        "notes": "Logs action to modlogs.",
    },
    "untimeout": {
        "category": "Moderation",
        "name": "/untimeout",
        "description": "Remove timeout restriction from a server member.",
        "usage": "/untimeout <user> [reason]",
        "parameters": [
            ("`user`", "Required", "Target member."),
            ("`reason`", "Optional", "Reason for removing timeout."),
        ],
        "subcommands": None,
        "permissions": "Moderate Members",
        "notes": "Restores member speech & interaction abilities.",
    },
    "warn": {
        "category": "Moderation",
        "name": "/warn",
        "description": "Issue a formal tracked warning to a server member with database logging and direct user notification.",
        "usage": "/warn <user> <reason>",
        "parameters": [
            ("`user`", "Required", "Member to warn."),
            ("`reason`", "Required", "Reason for the warning."),
        ],
        "subcommands": None,
        "permissions": "Moderate Members",
        "notes": "Logged to server modlogs and automatically delivered as a DM receipt to the member.",
    },
    "modlogs": {
        "category": "Moderation",
        "name": "/modlogs",
        "description": "View moderation action history for a specific user or recent server audit entries.",
        "usage": "/modlogs [user] [limit]",
        "parameters": [
            ("`user`", "Optional", "Filter modlogs by user."),
            ("`limit`", "Optional", "Max entries to display (Default: 10)."),
        ],
        "subcommands": None,
        "permissions": "Moderate Members",
        "notes": "Displays full history including bans, kicks, timeouts, warnings, and slowmode changes.",
    },
    "autolog": {
        "category": "Moderation",
        "name": "/autolog",
        "description": "Interactive control panel to configure the master AutoLog channel, event categories, batch toggles, and view 7-day event count statistics.",
        "usage": "/autolog",
        "parameters": None,
        "subcommands": None,
        "permissions": "Manage Guild",
        "notes": "Unified control panel with master toggles, category menus, channel select, and SQL COUNT(*) event summaries.",
    },

    # --- Activity ---
    "activity": {
        "category": "Activity",
        "name": "/activity",
        "description": "Server member activity tracking, points, leaderboards, role tiers, and trend graphs.",
        "usage": "/activity <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`leaderboard [days] [source]`", "View server activity leaderboard with pagination (Combined/Text/Voice)."),
            ("`roles`", "View configured activity role tiers, point requirements, and member counts."),
            ("`graph [user] [compare_with] [days]`", "Render visual activity trend graph with colored role tier bands."),
            ("`config`", "Interactive control panel to configure activity window, tiers, blacklists & multipliers."),
        ],
        "permissions": "Manage Guild (config subcommand only)",
        "notes": "Points are calculated dynamically over a configurable rolling timeframe.",
    },

    # --- Giveaway ---
    "giveaway": {
        "category": "Giveaway",
        "name": "/giveaway",
        "description": "Create and manage server giveaways with advanced entry requirements and auto-DM winner notifications.",
        "usage": "/giveaway <subcommand>",
        "subcommands": [
            ("`create [channel]`", "Launch step-by-step interactive giveaway setup modal & control panel."),
            ("`edit <giveaway_id> ...`", "Modify prize, duration (+30m/-1h), winners, cap, or claim info."),
            ("`pause <giveaway_id>`", "Pause an active giveaway to temporarily freeze entries and timer."),
            ("`resume <giveaway_id>`", "Resume a paused giveaway with timer compensation."),
            ("`info <giveaway_id>`", "View host analytics panel, ticket distribution, and top entrants."),
            ("`end <giveaway_id>`", "End an active giveaway early and pick winners immediately."),
            ("`reroll <giveaway_id> [winner_count]`", "Pick new winner(s) from eligible remaining entrants."),
            ("`cancel <giveaway_id>`", "Cancel an active giveaway without drawing winners."),
            ("`list`", "List all active and paused giveaways in this server."),
        ],
        "permissions": "Manage Events (create/edit/pause/resume/info/end/reroll/cancel)",
        "notes": "Features Game Theory Split or Steal modes, Odds Passports with live re-entry, progress bars, ticket multipliers, and DM verification.",
    },

    # --- AI & Research ---
    "ai": {
        "category": "AI",
        "name": "/ai",
        "description": "Interact with Dexel AI powered by Google Gemini, check daily token quotas, or set up automated AI channels.",
        "usage": "/ai <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`chat <prompt>`", "Send a direct prompt or task to Dexel AI with dynamic tool execution."),
            ("`usage`", "View your daily AI token usage progress and remaining quota."),
            ("`setup [channel] [pre_prompt]`", "Configure designated AI chat channel and custom system prompt."),
            ("`reset`", "Clear and reset AI conversation history for the current channel or DM."),
            ("`keys`", "Open BYOK Key Studio to configure your personal OpenAI / Gemini / OpenRouter keys."),
            ("`models`", "Inspect available LLM models, providers, and token rates."),
        ],
        "permissions": "Manage Guild (setup only)",
        "notes": "Includes a daily token quota; limits are defined in hyperparams.py.",
    },
    "summarize": {
        "category": "AI",
        "name": "/summarize",
        "description": "Generate an AI summary of recent messages in a channel filtered by count or topic.",
        "usage": "/summarize <channel> [limit] [since] [topic]",
        "parameters": [
            ("`channel`", "Required", "Channel to summarize."),
            ("`limit`", "Optional", "Number of messages to analyze (Default: 50)."),
            ("`since`", "Optional", "Duration window (e.g. `2h`, `1d`)."),
            ("`topic`", "Optional", "Specific focus topic to summarize."),
        ],
        "subcommands": None,
        "permissions": "None",
        "notes": "Summaries are generated by Google Gemini.",
    },
    "paper": {
        "category": "AI",
        "name": "/paper",
        "description": "Search arXiv academic research papers with interactive pagination, multi-mode AI analysis (Key Insights, Deep Dive, ELI5), and custom Q&A.",
        "usage": "/paper <query>",
        "parameters": [("`query`", "Required", "Paper title, topic, URL, or arXiv ID.")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Features multi-result browsing, direct links (PDF, HTML, HF, Code), and interactive AI analysis powered by Google Gemini.",
    },
    "imagine": {
        "category": "AI",
        "name": "/imagine",
        "description": "Generate high-resolution AI images, concept art, and illustrations using FLUX.1 Schnell, Z-Image Turbo, Dreamshaper 8 LCM, or FLUX.2 Klein 4B.",
        "usage": "/imagine <prompt> [model] [aspect_ratio] [negative] [nologo] [seed]",
        "parameters": [
            ("`prompt`", "Required", "Text description of the image to generate."),
            ("`model`", "Optional", "Choice of FLUX (500k tokens), Z-Image (1M tokens), Dreamshaper (25k tokens), or Klein (1.25M tokens)."),
            ("`aspect_ratio`", "Optional", "Square (1:1), Landscape (16:9), Portrait (9:16), 4:3, or 3:2."),
            ("`negative`", "Optional", "Elements, styles, or artifacts to avoid."),
            ("`nologo`", "Optional", "Suppress watermark on image (Default: True)."),
            ("`seed`", "Optional", "Specific random seed integer for reproducible results."),
        ],
        "subcommands": None,
        "permissions": "None",
        "notes": "Powered by Pollinations AI with instant image rendering and token quota tracking.",
    },

    # --- Server & Greetings ---
    "greeting": {
        "category": "Server",
        "name": "/greeting",
        "description": "Interactive control panel for join/leave greetings, dynamic placeholders, inviter tracking & auto-roles.",
        "usage": "/greeting",
        "parameters": None,
        "subcommands": None,
        "permissions": "Manage Guild",
        "notes": "Opens the button-driven Control Panel to manage Join & Leave channels, Pillow graphic cards, formats, dynamic placeholders ({mention}, {server}, {joined_duration}, etc.), live test preview, and auto-roles.",
    },
    "server": {
        "category": "Server",
        "name": "/server",
        "description": "Display detailed information about this server including members, channels, security level, boost status, and custom server info.",
        "usage": "/server",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Server administrators can use the interactive modal button to set or update custom server guidelines and info.",
    },
    "getstarted": {
        "category": "Server",
        "name": "/getstarted",
        "description": "Interactive setup launchpad, live server audit checklist, and member quickstart tour.",
        "usage": "/getstarted",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Admin checklist audits AutoLog, Welcomer, Leveling, Starboard, AI, Tickets, Feeds, and Counting.",
    },
    "invites": {
        "category": "Server",
        "name": "/invites",
        "description": "Track server invites, member balances, growth timelines, and graphic leaderboards.",
        "usage": "/invites <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`balance [user]`", "Check total, real, leave, and fake invites for a user."),
            ("`leaderboard`", "View server top inviter rankings with Pillow graphic leaderboard."),
            ("`graph [days]`", "Render member growth and join timeline graph."),
        ],
        "permissions": "None",
        "notes": "Tracks vanity invites, regular invites, and member leaves.",
    },

    # --- Games ---
    "counting": {
        "category": "Games",
        "name": "/counting",
        "description": "Mathematical counting game for your server. Members count up from 0 in sequence.",
        "usage": "/counting <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`setup <channel>`", "Set the designated channel where the counting game runs."),
            ("`reset`", "Reset the current count back to 0."),
            ("`stats`", "View server counting statistics, current count, and high score records."),
            ("`disable`", "Disable counting game in the server."),
        ],
        "permissions": "Manage Guild",
        "notes": "Supports safe math evaluation (+, -, *, /). Prevents consecutive counting by the same member.",
    },

    # --- Music ---
    "play": {
        "category": "Music",
        "name": "/play",
        "description": "Search and play a song or playlist from YouTube, Spotify, SoundCloud, etc.",
        "usage": "/play <query>",
        "parameters": [("`query`", "Required", "Song name, URL, or playlist link.")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Powered by Lavalink v4. Connects to your current voice channel.",
    },
    "queue": {
        "category": "Music",
        "name": "/queue",
        "description": "View upcoming tracks in the server music queue with pagination.",
        "usage": "/queue [page]",
        "parameters": [("`page`", "Optional", "Queue page number to view.")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Shows currently playing song, queue length, and total duration.",
    },
    "nowplaying": {
        "category": "Music",
        "name": "/nowplaying",
        "description": "Display the currently playing song with interactive player control buttons.",
        "usage": "/nowplaying",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Interactive controls: Pause/Resume, Skip, Loop, Shuffle, and Stop.",
    },
    "pause": {
        "category": "Music",
        "name": "/pause",
        "description": "Pause current music playback.",
        "usage": "/pause",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "resume": {
        "category": "Music",
        "name": "/resume",
        "description": "Resume paused music playback.",
        "usage": "/resume",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "skip": {
        "category": "Music",
        "name": "/skip",
        "description": "Vote or force-skip the currently playing song.",
        "usage": "/skip",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "stop": {
        "category": "Music",
        "name": "/stop",
        "description": "Stop playback, clear the queue, and reset the music player.",
        "usage": "/stop",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "volume": {
        "category": "Music",
        "name": "/volume",
        "description": "Adjust the music player volume level (0 to 150%).",
        "usage": "/volume <level>",
        "parameters": [("`level`", "Required", "Volume percentage (0-150).")],
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "shuffle": {
        "category": "Music",
        "name": "/shuffle",
        "description": "Randomize the order of songs currently in the queue.",
        "usage": "/shuffle",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "loop": {
        "category": "Music",
        "name": "/loop",
        "description": "Set track or queue loop mode.",
        "usage": "/loop <mode>",
        "parameters": [("`mode`", "Required", "Loop mode: off, track, or queue.")],
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "seek": {
        "category": "Music",
        "name": "/seek",
        "description": "Jump to a specific timestamp in the current song.",
        "usage": "/seek <position>",
        "parameters": [("`position`", "Required", "Timestamp like 1:30 or seconds like 90.")],
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "leave": {
        "category": "Music",
        "name": "/leave",
        "description": "Disconnect the bot from the voice channel.",
        "usage": "/leave",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },

    # --- Utility & Feeds ---
    "starboard": {
        "category": "Utility",
        "name": "/starboard",
        "description": "Community reaction highlights showcase and star leaderboards.",
        "usage": "/starboard <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`config`", "Open interactive Starboard Control Panel (channel, threshold, emoji, self-star)."),
            ("`leaderboard`", "View top starred messages and members in the server."),
        ],
        "permissions": "Manage Guild (config subcommand only)",
        "notes": "Automatically highlights community-favorited messages into a designated showcase channel.",
    },
    "afk": {
        "category": "Utility",
        "name": "/afk",
        "description": "Set your AFK status with an optional message and scope (Server or Global).",
        "usage": "/afk [reason] [scope]",
        "parameters": [
            ("`reason`", "Optional", "AFK reason or note to display when mentioned."),
            ("`scope`", "Optional", "Scope: server (current server only) or global (all servers)."),
        ],
        "subcommands": None,
        "permissions": "None",
        "notes": "Logs mentions and messages while away and delivers an inbox summary upon return.",
    },
    "afkclear": {
        "category": "Utility",
        "name": "/afkclear",
        "description": "Manually clear your active AFK status without sending a chat message.",
        "usage": "/afkclear",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "afkconfig": {
        "category": "Utility",
        "name": "/afkconfig",
        "description": "Interactive control panel for server AFK settings (nickname prefixes, inbox notifications).",
        "usage": "/afkconfig",
        "parameters": None,
        "subcommands": None,
        "permissions": "Manage Guild",
        "notes": None,
    },
    "afkstatus": {
        "category": "Utility",
        "name": "/afkstatus",
        "description": "Check whether you or another member is currently AFK.",
        "usage": "/afkstatus [user]",
        "parameters": [("`user`", "Optional", "Target member to check.")],
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "afklist": {
        "category": "Utility",
        "name": "/afklist",
        "description": "View all members currently marked AFK in this server.",
        "usage": "/afklist",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "translate": {
        "category": "Utility",
        "name": "/translate",
        "description": "Translate text into any supported target language using Google Translate.",
        "usage": "/translate <text> [target_language]",
        "parameters": [
            ("`text`", "Required", "Text content to translate."),
            ("`target_language`", "Optional", "Target language name or code (default: English)."),
        ],
        "subcommands": None,
        "permissions": "None",
        "notes": "Also available by right-clicking any message -> Apps -> Translate to English.",
    },
    "remind": {
        "category": "Utility",
        "name": "/remind",
        "description": "Create and manage personal reminders with natural language scheduling.",
        "usage": "/remind <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`create <when> <what>`", "Set a reminder (e.g. `in 2 hours call John`, `tomorrow at 9am`)."),
            ("`list`", "View your active scheduled reminders with interactive snooze and cancel buttons."),
            ("`cancel <id>`", "Cancel a specific pending reminder."),
            ("`clear`", "Clear all your pending reminders."),
        ],
        "permissions": "None",
        "notes": "Supports natural language parsing and localized timezones from /settings.",
    },
    "feed": {
        "category": "Utility",
        "name": "/feed",
        "description": "Configure automated content feeds (Reddit, YouTube) with customizable channels, mentions, and webhooks.",
        "usage": "/feed config",
        "parameters": None,
        "subcommands": [
            ("`config`", "Open the interactive feeds control panel to view, add, or edit subscriptions."),
        ],
        "permissions": "Manage Guild",
        "notes": "The per-guild feed limit and polling interval are defined in hyperparams.py.",
    },
    "profile": {
        "category": "Utility",
        "name": "/profile",
        "description": "View an interactive multi-tab user profile card (Overview, About & Memory, Server Info).",
        "usage": "/profile [user]",
        "parameters": [("`user`", "Optional", "Target member. Defaults to yourself.")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Includes customized 'About Me' bio and AI memory history.",
    },
    "setabout": {
        "category": "Utility",
        "name": "/setabout",
        "description": "Set your custom plain text 'About Me' bio for your profile card.",
        "usage": "/setabout <about>",
        "parameters": [("`about`", "Required", "Bio text (up to 500 characters).")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Displayed on your `/profile` card under the About tab.",
    },
    "leetcode": {
        "category": "Utility",
        "name": "/leetcode",
        "description": "Fetch LeetCode problem-solving statistics, global rank, and difficulty breakdown for a user.",
        "usage": "/leetcode <userid>",
        "parameters": [("`userid`", "Required", "LeetCode username to look up.")],
        "subcommands": None,
        "permissions": "None",
        "notes": "Fetches live GraphQL data from LeetCode.",
    },
    "settings": {
        "category": "Utility",
        "name": "/settings",
        "description": "Manage personal notification preferences (Activity DM alerts).",
        "usage": "/settings",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Interactive toggle buttons for notification categories.",
    },
    "ticket": {
        "category": "Utility",
        "name": "/ticket",
        "description": "Multi-purpose ticketing system management commands.",
        "usage": "/ticket <subcommand>",
        "parameters": None,
        "subcommands": [
            ("`config`", "Launch step-by-step setup wizard or view configuration panel with control buttons."),
            ("`close`", "Close current ticket channel, lock messaging, and generate AI transcript summary."),
        ],
        "permissions": "Manage Guild (for config)",
        "notes": "Powered by native autonomous ReAct AI for support assistance, tool execution, staff escalation, and auto-close timeouts.",
    },
    "transcribe": {
        "category": "Utility",
        "name": "/transcribe",
        "description": "Transcribe an audio file or voice message into text using Groq Whisper.",
        "usage": "/transcribe <file> [language] [translate_to_english]",
        "parameters": [
            ("`file`", "Required", "Audio file or voice message to transcribe."),
            ("`language`", "Optional", "Spoken language hint (e.g. `en`, `es`, `fr`, `hi`, `ja`)."),
            ("`translate_to_english`", "Optional", "Translate non-English speech directly into English."),
        ],
        "subcommands": None,
        "permissions": "None",
        "notes": "Powered by Groq Whisper Large V3 Turbo. Also available via Right-Click message -> Apps -> Transcribe Audio.",
    },

    # --- Bot Info ---
    "about": {
        "category": "Bot",
        "name": "/about",
        "description": "Shows information about Dexel: latency, uptime, servers, users, database pool status, and owner controls.",
        "usage": "/about",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Includes interactive metric refresh and owner security controls.",
    },
    "invite": {
        "category": "Bot",
        "name": "/invite",
        "description": "Get invite links to add Dexel to your server or join the support server.",
        "usage": "/invite",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": "Includes quick-access link buttons for the server invite and support server.",
    },
    "ping": {
        "category": "Bot",
        "name": "/ping",
        "description": "Check the bot's current WebSocket latency in milliseconds.",
        "usage": "/ping",
        "parameters": None,
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
    "help": {
        "category": "Bot",
        "name": "/help",
        "description": "Browse all commands by category or look up details for a specific command.",
        "usage": "/help [command]",
        "parameters": [("`command`", "Optional", "Specific command name to inspect.")],
        "subcommands": None,
        "permissions": "None",
        "notes": None,
    },
}

CATEGORIES: Dict[str, Tuple[str, str]] = {
    "home": (
        "Home",
        "Welcome to Dexel! Use the category buttons above to explore all features, "
        "or run `/help <command>` for detailed parameter information.\n\n"
        "**Categories**\n"
        f"{EMOJI_REPLYCONT} **Moderation** — AutoLog, dehoist, bans, kicks, timeouts & warns\n"
        f"{EMOJI_REPLYCONT} **Activity** — Member tracking, leaderboards & role tiers\n"
        f"{EMOJI_REPLYCONT} **Music** — High-fidelity audio streaming & queue management\n"
        f"{EMOJI_REPLYCONT} **AI & Research** — Gemini AI chat, BYOK, image gen & papers\n"
        f"{EMOJI_REPLYCONT} **Giveaway** — Split or Steal giveaways & odds passports\n"
        f"{EMOJI_REPLYCONT} **Server** — Welcomer banners, invite analytics & guidelines\n"
        f"{EMOJI_REPLYCONT} **Games** — Community mathematical counting minigame\n"
        f"{EMOJI_REPLYCONT} **Utility** — Starboard, AFK inbox, reminders, tickets & feeds\n"
        f"{EMOJI_REPLY} **Bot Info** — Live metrics, latency & invite links",
    ),
    "moderation": (
        "Moderation",
        "Server moderation & audit tools.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/autolog` — Audit logging master panel\n"
        f"{EMOJI_REPLYCONT} `/dehoist` — Interactive nickname sanitization center\n"
        f"{EMOJI_REPLYCONT} `/nuke` — Reset and clone channel to wipe messages\n"
        f"{EMOJI_REPLYCONT} `/slowmode` — Channel slowmode configuration\n"
        f"{EMOJI_REPLYCONT} `/warn` — Issue formal member warning\n"
        f"{EMOJI_REPLYCONT} `/ban` — Ban user with tempban support\n"
        f"{EMOJI_REPLYCONT} `/kick` — Kick member from the server\n"
        f"{EMOJI_REPLYCONT} `/timeout` — Apply or remove member timeout\n"
        f"{EMOJI_REPLYCONT} `/unban` — Unban member by ID or tag\n"
        f"{EMOJI_REPLYCONT} `/untimeout` — Clear member timeout\n"
        f"{EMOJI_REPLY} `/modlogs` — View moderation history logs",
    ),
    "activity": (
        "Activity",
        "Server activity tracking & role rewards.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/profile` — Your activity points, tier & breakdown\n"
        f"{EMOJI_REPLYCONT} `/activity leaderboard` — Server activity rankings\n"
        f"{EMOJI_REPLYCONT} `/activity roles` — Configure role tier rewards\n"
        f"{EMOJI_REPLYCONT} `/activity graph` — Visual activity trend graph\n"
        f"{EMOJI_REPLY} `/activity config` — Tracking toggles & rate limits",
    ),
    "music": (
        "Music",
        "High-fidelity music streaming powered by Lavalink v4.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/play` — Stream music from YouTube, Spotify, SoundCloud\n"
        f"{EMOJI_REPLYCONT} `/queue` — View track queue and upcoming songs\n"
        f"{EMOJI_REPLYCONT} `/nowplaying` — Interactive player card with controls\n"
        f"{EMOJI_REPLYCONT} `/pause` & `/resume` — Pause or resume track playback\n"
        f"{EMOJI_REPLYCONT} `/skip` — Vote or force-skip the current track\n"
        f"{EMOJI_REPLYCONT} `/stop` — Stop playback and clear the queue\n"
        f"{EMOJI_REPLYCONT} `/volume` — Adjust music playback volume (0-150%)\n"
        f"{EMOJI_REPLYCONT} `/shuffle` — Randomize songs in queue\n"
        f"{EMOJI_REPLYCONT} `/loop` — Set repeat mode (off, track, queue)\n"
        f"{EMOJI_REPLYCONT} `/seek` — Jump to specific timestamp in song\n"
        f"{EMOJI_REPLY} `/leave` — Disconnect bot from voice channel",
    ),
    "giveaway": (
        "Giveaway",
        "Interactive giveaway management system.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/giveaway create` — Step-by-step giveaway wizard\n"
        f"{EMOJI_REPLYCONT} `/giveaway edit` — Modify prize, duration, or cap\n"
        f"{EMOJI_REPLYCONT} `/giveaway pause` — Freeze active giveaway\n"
        f"{EMOJI_REPLYCONT} `/giveaway resume` — Resume paused giveaway\n"
        f"{EMOJI_REPLYCONT} `/giveaway info` — View analytics & odds panel\n"
        f"{EMOJI_REPLYCONT} `/giveaway end` — End active giveaway early\n"
        f"{EMOJI_REPLYCONT} `/giveaway reroll` — Reroll giveaway winner(s)\n"
        f"{EMOJI_REPLYCONT} `/giveaway cancel` — Cancel active giveaway\n"
        f"{EMOJI_REPLY} `/giveaway list` — List active server giveaways",
    ),
    "ai": (
        "AI & Research",
        "AI powered by Google Gemini, BYOK key studio & research tools.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/ai chat` — Direct prompt chat with Dexel AI\n"
        f"{EMOJI_REPLYCONT} `/ai keys` — Open BYOK Key Studio for custom API keys\n"
        f"{EMOJI_REPLYCONT} `/ai models` — View model registry and rates\n"
        f"{EMOJI_REPLYCONT} `/ai usage` — View daily token quota tracker\n"
        f"{EMOJI_REPLYCONT} `/ai setup` — Interactive AI Control Center\n"
        f"{EMOJI_REPLYCONT} `/ai reset` — Clear channel conversation context\n"
        f"{EMOJI_REPLYCONT} `/imagine` — Generate AI images with FLUX / SD\n"
        f"{EMOJI_REPLYCONT} `/summarize` — Summarize recent channel messages\n"
        f"{EMOJI_REPLY} `/paper` — Search arXiv papers with ELI5 breakdown",
    ),
    "server": (
        "Server",
        "Server customization, invite analytics & onboarding tools.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/getstarted` — Server setup checklist & audit\n"
        f"{EMOJI_REPLYCONT} `/greeting` — Custom welcome/goodbye graphic banners\n"
        f"{EMOJI_REPLYCONT} `/invites balance` — Check real and fake invites\n"
        f"{EMOJI_REPLYCONT} `/invites leaderboard` — Inviter leaderboard\n"
        f"{EMOJI_REPLYCONT} `/invites graph` — Server member growth timeline\n"
        f"{EMOJI_REPLY} `/server` — Server statistics & custom overview",
    ),
    "games": (
        "Games",
        "Interactive community server games.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/counting setup` — Configure counting game channel\n"
        f"{EMOJI_REPLYCONT} `/counting stats` — High score records & statistics\n"
        f"{EMOJI_REPLYCONT} `/counting reset` — Reset count back to 0\n"
        f"{EMOJI_REPLY} `/counting disable` — Disable counting in channel",
    ),
    "utility": (
        "Utility",
        "Feeds, starboard, AFK inbox, reminders, tickets, and profile.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/starboard config` — Reaction showcase panel\n"
        f"{EMOJI_REPLYCONT} `/afk` — Multi-scope AFK status with inbox delivery\n"
        f"{EMOJI_REPLYCONT} `/translate` — Instant text & context translation\n"
        f"{EMOJI_REPLYCONT} `/remind create` — Natural language reminders\n"
        f"{EMOJI_REPLYCONT} `/feed config` — Automated RSS/YouTube feeds\n"
        f"{EMOJI_REPLYCONT} `/ticket config` — Support ticket panel setup\n"
        f"{EMOJI_REPLYCONT} `/profile` — Interactive multi-tab profile card\n"
        f"{EMOJI_REPLYCONT} `/setabout` — Set custom profile biography\n"
        f"{EMOJI_REPLYCONT} `/leetcode` — LeetCode profile statistics\n"
        f"{EMOJI_REPLY} `/settings` — Timezone & alert preferences",
    ),
    "bot": (
        "Bot Info",
        "Information & bot status commands.\n\n"
        "**Commands**\n"
        f"{EMOJI_REPLYCONT} `/about` — System metrics, shards & uptime\n"
        f"{EMOJI_REPLYCONT} `/invite` — Invite Dexel or join support server\n"
        f"{EMOJI_REPLYCONT} `/ping` — Check WebSocket & API latency\n"
        f"{EMOJI_REPLY} `/help` — Interactive help menu & lookup",
    ),
}


class HelpLayoutView(discord.ui.LayoutView):
    """Modern Components V2 Command Hub with nested category buttons and links."""

    def __init__(self, author_id: int, current_category: str = "home") -> None:
        super().__init__(timeout=180)
        self.author_id = author_id
        self.current_category = current_category
        self._build()

    def _build(self) -> None:
        self.clear_items()

        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Title
        cat_title, cat_content = CATEGORIES.get(self.current_category, ("Home", ""))
        container.add_item(discord.ui.TextDisplay(f"### 🛡️ Dexel Command Hub ({cat_title})"))

        # Category Tab Buttons (INSIDE container)
        row1 = discord.ui.ActionRow()
        row2 = discord.ui.ActionRow()

        cats_row1 = [
            ("home", "Home"),
            ("moderation", "Moderation"),
            ("activity", "Activity"),
            ("music", "Music"),
            ("ai", "AI"),
        ]
        cats_row2 = [
            ("giveaway", "Giveaway"),
            ("server", "Server"),
            ("games", "Games"),
            ("utility", "Utility"),
            ("bot", "Bot Info"),
        ]

        for key, label in cats_row1:
            style = discord.ButtonStyle.primary if key == self.current_category else discord.ButtonStyle.secondary
            btn = discord.ui.Button(label=label, style=style, custom_id=f"help_cat_{key}")
            btn.callback = self._make_callback(key)
            row1.add_item(btn)

        for key, label in cats_row2:
            style = discord.ButtonStyle.primary if key == self.current_category else discord.ButtonStyle.secondary
            btn = discord.ui.Button(label=label, style=style, custom_id=f"help_cat_{key}")
            btn.callback = self._make_callback(key)
            row2.add_item(btn)

        container.add_item(row1)
        container.add_item(row2)

        # Native Separator (renders the actual Discord thin horizontal divider line)
        container.add_item(discord.ui.Separator(visible=True))

        # Command list for this category
        container.add_item(discord.ui.TextDisplay(cat_content))

        # Bottom Separator & Footer microcopy
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Dexel Help • Click categories above or run `/help <command>` for parameter details."))

        # Link Buttons Row (Inside Container)
        link_row = discord.ui.ActionRow()
        if config.GUILD_INVITE_LINK:
            link_row.add_item(discord.ui.Button(label="Support Server", emoji="💬", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))

        container.add_item(link_row)
        self.add_item(container)

    def _make_callback(self, cat_key: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("This interactive menu is not for you.", ephemeral=True)
                return
            self.current_category = cat_key
            self._build()
            await interaction.response.edit_message(view=self)
        return callback


def build_command_layout_view(key: str) -> discord.ui.LayoutView:
    """Builds a Components V2 LayoutView for a specific command lookup."""
    cmd = COMMANDS[key]
    view = discord.ui.LayoutView(timeout=120)
    container = discord.ui.Container(accent_color=COLOR_DEFAULT)

    # Title & Description
    container.add_item(discord.ui.TextDisplay(f"### Command: `{cmd['name']}`\n*{cmd['description']}*"))
    container.add_item(discord.ui.Separator(visible=True))

    # Overview
    overview_text = (
        f"**Overview**\n"
        f"{EMOJI_REPLYCONT} **Category:** {cmd.get('category', 'General')}\n"
        f"{EMOJI_REPLYCONT} **Permissions:** `{cmd.get('permissions', 'None')}`\n"
        f"{EMOJI_REPLY} **Usage:** `{cmd.get('usage', '')}`"
    )
    container.add_item(discord.ui.TextDisplay(overview_text))

    # Parameters
    if cmd.get("parameters"):
        param_lines = []
        for i, (name, req, desc) in enumerate(cmd["parameters"]):
            prefix = EMOJI_REPLY if i == len(cmd["parameters"]) - 1 else EMOJI_REPLYCONT
            param_lines.append(f"{prefix} {name} `[{req}]` — {desc}")
        container.add_item(discord.ui.TextDisplay(f"**Parameters**\n" + "\n".join(param_lines)))

    # Subcommands
    if cmd.get("subcommands"):
        sub_lines = []
        for i, (name, desc) in enumerate(cmd["subcommands"]):
            prefix = EMOJI_REPLY if i == len(cmd["subcommands"]) - 1 else EMOJI_REPLYCONT
            sub_lines.append(f"{prefix} `{name}` — {desc}")
        container.add_item(discord.ui.TextDisplay(f"**Subcommands**\n" + "\n".join(sub_lines)))

    if cmd.get("notes"):
        container.add_item(discord.ui.TextDisplay(f"**Notes**\n{EMOJI_REPLY} {cmd['notes']}"))

    container.add_item(discord.ui.Separator(visible=True))
    container.add_item(discord.ui.TextDisplay("-# Dexel Help • Run /help to view all categories"))

    # Link Buttons Row
    link_row = discord.ui.ActionRow()
    if config.GUILD_INVITE_LINK:
        link_row.add_item(discord.ui.Button(label="Support", emoji="💬", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))

    container.add_item(link_row)
    view.add_item(container)
    return view


class Help(commands.Cog):
    """Interactive help system."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def command_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        choices = [
            app_commands.Choice(name=f"/{k}", value=k)
            for k in COMMANDS.keys()
            if current.lower() in k.lower()
        ]
        return choices[:25]

    @app_commands.command(name="help", description="Browse Dexel's commands or look up a specific one.")
    @command_cooldown(1, 3.0)
    @app_commands.describe(command="A specific command to look up.")
    @app_commands.autocomplete(command=command_autocomplete)
    async def help_command(
        self,
        interaction: discord.Interaction,
        command: Optional[str] = None,
    ) -> None:
        if command and command in COMMANDS:
            view = build_command_layout_view(command)
            await interaction.response.send_message(view=view)
        else:
            view = HelpLayoutView(author_id=interaction.user.id, current_category="home")
            await interaction.response.send_message(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))

