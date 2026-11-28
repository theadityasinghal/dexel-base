import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord.ext import commands

logger = logging.getLogger("dexel.command_gate")


# Catalog of Modules & Commands
MODULE_CATALOG: Dict[str, Dict[str, Any]] = {
    "moderation": {
        "name": "Moderation",
        "description": "Ban, kick, timeout, unban, untimeout, slowmode, warn, nuke channel wipe, and modlogs.",
        "commands": ["ban", "kick", "timeout", "unban", "untimeout", "slowmode", "warn", "nuke", "modlogs"],
        "has_config_gate": False,
        "config_command": "server",
    },
    "autolog": {
        "name": "AutoLog",
        "description": "Comprehensive automated audit logging for server events, roles, channels, and messages.",
        "commands": ["autolog"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "autolog",
    },
    "dehoist": {
        "name": "Dehoist",
        "description": "Automatic renaming of member nicknames that hoist themselves to the top of member lists.",
        "commands": ["dehoist"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "dehoist",
    },
    "activity": {
        "name": "Activity",
        "description": "Text and voice activity point tracking, activity role tiers, and leaderboard rankings.",
        "commands": ["activity"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "activity setup",
    },
    "starboard": {
        "name": "Starboard",
        "description": "Reaction threshold highlights, starboard channel posts, and leaderboard tracking.",
        "commands": ["starboard"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "starboard setup",
    },
    "counting": {
        "name": "Counting",
        "description": "Interactive server counting game channel with streaks, leaderboards, and high scores.",
        "commands": ["counting"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "counting setup",
    },
    "tickets": {
        "name": "Tickets",
        "description": "Ticket panels, channel creation, role routing, transcript logging, and AI auto-response.",
        "commands": ["ticket"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "ticket setup",
    },
    "greetings": {
        "name": "Greetings",
        "description": "Rich welcome and leave cards, auto-roles, delayed roles, and verification gate.",
        "commands": ["greetings"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "greetings",
    },
    "invites": {
        "name": "Invites",
        "description": "Real-time invite tracking, fake/left detection, recruiter leaderboards, and invite roles.",
        "commands": ["invites"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "invites setup",
    },
    "feeds": {
        "name": "Feeds",
        "description": "Automated Reddit, YouTube, and GitHub subscriptions delivered to channels.",
        "commands": ["feeds"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "feeds",
    },
    "ai": {
        "name": "AI Assistant",
        "description": "AI chat assistant, message summaries, audio transcription, research papers and image generation.",
        "commands": ["ai", "imagine", "paper", "summarise", "summarize", "transcribe"],
        "has_config_gate": False,
        "config_command": "ai config",
    },
    "giveaways": {
        "name": "Giveaways",
        "description": "Automated giveaways with participant requirements, bonus entry multipliers, and split-or-steal.",
        "commands": ["giveaway"],
        "has_config_gate": True,
        "default_config_gate": True,
        "config_command": "giveaway setup",
    },
    "music": {
        "name": "Music",
        "description": "High-fidelity audio streaming, queue management, volume control, and interactive DJ booths.",
        "commands": ["play", "skip", "queue", "music", "playlist"],
        "has_config_gate": False,
        "config_command": "server",
    },
    "utility": {
        "name": "Utilities",
        "description": "LeetCode daily challenge lookup, timed reminders, and language translation.",
        "commands": ["leetcode", "remind", "translate"],
        "has_config_gate": False,
        "config_command": "server",
    },
    "user": {
        "name": "User & AFK",
        "description": "User profile cards, AFK status alerts with mention logging, and personal preferences.",
        "commands": ["profile", "afk", "settings"],
        "has_config_gate": True,
        "default_config_gate": False,
        "config_command": "afk setup",
        # Don't rely on the AFK listeners, so they keep working while the module is disabled
        "config_gate_exempt": ["profile", "settings"],
    },
}

# Modules with a configGate, and the state a guild gets before an admin touches it.
# Policy: OFF when the feature needs constant event listeners or polling, ON otherwise.
CONFIG_GATE_DEFAULTS: Dict[str, bool] = {
    key: bool(info.get("default_config_gate", False))
    for key, info in MODULE_CATALOG.items()
    if info.get("has_config_gate")
}

# Inverted mapping: command_name -> module_key
COMMAND_TO_MODULE: Dict[str, str] = {}
for mod_key, mod_info in MODULE_CATALOG.items():
    for cmd in mod_info["commands"]:
        COMMAND_TO_MODULE[cmd.lower()] = mod_key

# Core commands that are exempt from disabling to prevent administrative lockouts
CORE_COMMANDS: Set[str] = {
    "server",
    "help",
    "invite",
    "about",
    "ping",
    "dashboard",
    "embed",
}

# View classes are mapped to a module by the package they are defined in, so
# buttons/selects on already-posted panels obey the same commandGate as the commands.
# Longest prefix wins; modules not listed (meta, premium, the /server hub) are never gated.
VIEW_MODULE_PREFIXES: Dict[str, Optional[str]] = {
    "cogs.server.server": None,
    "cogs.giveaways": "giveaways",
    "cogs.tickets": "tickets",
    "cogs.server.activity": "activity",
    "cogs.server.invites": "invites",
    "cogs.server.greetings": "greetings",
    "cogs.moderation.dehoist": "dehoist",
    "cogs.moderation.autolog": "autolog",
    "cogs.moderation.moderation": "moderation",
    "utils.autolog_dispatcher": "moderation",
    "cogs.feeds": "feeds",
    "cogs.ai": "ai",
    "utils.agent": "ai",
    "cogs.user.afk": "user",
    "cogs.user.profile": "user",
    "cogs.user.settings": "user",
    "cogs.music": "music",
    "cogs.starboard": "starboard",
    "cogs.games": "counting",
    "cogs.utility": "utility",
}


def module_for_class(cls: type) -> Optional[str]:
    """Resolve the gated module that owns a view class (None = never gated)."""
    return module_for_path(getattr(cls, "__module__", "") or "")


def module_for_path(mod_path: str) -> Optional[str]:
    """The module that owns a Python module path (cogs.tickets.tickets_ui -> tickets), or None."""
    best: Optional[str] = None
    best_len = -1
    for prefix, module in VIEW_MODULE_PREFIXES.items():
        if (mod_path == prefix or mod_path.startswith(prefix)) and len(prefix) > best_len:
            best, best_len = module, len(prefix)
    return best


def _channel_ids(rule: Any, allow_key: str, deny_key: str) -> Tuple[Set[int], Set[int]]:
    if not isinstance(rule, dict):
        return set(), set()
    allowed = {int(c) for c in rule.get(allow_key, []) or [] if str(c).isdigit()}
    denied = {int(c) for c in rule.get(deny_key, []) or [] if str(c).isdigit()}
    return allowed, denied


def _rule_enabled(rule: Any) -> bool:
    return bool(rule.get("enabled", True)) if isinstance(rule, dict) else bool(rule)


def _format_mentions(channel_ids: Set[int], limit: int = 20) -> str:
    ordered = sorted(channel_ids)
    text = ", ".join(f"<#{ch}>" for ch in ordered[:limit])
    if len(ordered) > limit:
        text += f" and {len(ordered) - limit} more"
    return text


class CommandGate:
    """
    Centralized in-memory command governance and feature gating service.
    Provides sub-microsecond checks on every slash command invocation.
    """

    # Cache: guild_id -> (modules_dict, commands_dict, expires_at), monotonic clock
    _cache: Dict[int, Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], float]] = {}
    CACHE_TTL: float = 600.0  # 10 minutes
    ERROR_RETRY_SECONDS: float = 5.0
    _generation: int = 0  # bumped by invalidate(); a read that raced a write doesn't cache its old result

    # Fixed lock pool to prevent redundant database fetches without unbounded growth
    _locks: List[asyncio.Lock] = [asyncio.Lock() for _ in range(64)]

    @classmethod
    def invalidate(cls, guild_id: Optional[int] = None) -> None:
        """Invalidate the in-memory rules cache for a guild, or all guilds."""
        cls._generation += 1
        if guild_id is not None:
            cls._cache.pop(guild_id, None)
        else:
            cls._cache.clear()

    @classmethod
    def set_cached_rules(
        cls,
        guild_id: int,
        modules: Dict[str, bool],
        commands: Dict[str, Dict[str, Any]],
    ) -> None:
        """Directly populate or update the in-memory cache for a guild."""
        cls._cache[guild_id] = (modules, commands, time.monotonic() + cls.CACHE_TTL)

    @classmethod
    async def get_guild_rules(
        cls,
        bot: commands.Bot,
        guild_id: int,
    ) -> Tuple[Dict[str, bool], Dict[str, Dict[str, Any]]]:
        """Fetch guild rules from the in-memory cache, loading from the database if absent or expired."""
        entry = cls._cache.get(guild_id)
        if entry and time.monotonic() < entry[2]:
            return entry[0], entry[1]

        async with cls._locks[guild_id % len(cls._locks)]:
            # Double check after acquiring lock
            entry = cls._cache.get(guild_id)
            if entry and time.monotonic() < entry[2]:
                return entry[0], entry[1]

            db = getattr(bot, "db_manager", None)
            if not db and getattr(bot, "db_pool", None):
                from utils.db import DatabaseManager
                db = DatabaseManager(bot.db_pool)

            generation = cls._generation
            try:
                if db is None:
                    raise RuntimeError("database unavailable")
                res = await db.get_guild_command_rules(guild_id)
            except Exception as e:
                logger.warning(f"Failed to fetch command rules for guild {guild_id}: {e}")
                # Stale-on-error: keep enforcing the last known rules rather than lifting every
                # restriction. Guilds never loaded fall back to "no rules" until the DB returns.
                modules, commands_rules = (entry[0], entry[1]) if entry else ({}, {})
                cls._cache[guild_id] = (modules, commands_rules, time.monotonic() + cls.ERROR_RETRY_SECONDS)
                return modules, commands_rules

            modules = res.get("modules", {})
            commands_rules = res.get("commands", {})
            if generation == cls._generation:
                cls._cache[guild_id] = (modules, commands_rules, time.monotonic() + cls.CACHE_TTL)
            return modules, commands_rules

    @classmethod
    async def is_module_enabled(
        cls,
        bot: commands.Bot,
        guild_id: Optional[int],
        module_name: str,
    ) -> bool:
        """Whether commandGate permits this module in the guild (True in DMs or when unconfigured)."""
        if not guild_id:
            return True
        modules, _ = await cls.get_guild_rules(bot, guild_id)
        return _rule_enabled(modules.get(module_name.lower(), True))

    @classmethod
    def _check_module_rule(
        cls,
        mod_key: str,
        modules: Dict[str, Any],
        active_channels: Set[int],
    ) -> Optional[str]:
        """Return a rejection reason if the module-level commandGate blocks this context."""
        mod_val = modules.get(mod_key, True)
        mod_name = MODULE_CATALOG.get(mod_key, {}).get("name", mod_key.title())
        if not _rule_enabled(mod_val):
            return (
                f"The **{mod_name}** module's commands are disabled in this server.\n"
                f"A server manager can enable them in `/dashboard` → Modules."
            )
        allowed, denied = _channel_ids(mod_val, "allowed_channels", "disallowed_channels")
        if active_channels:
            if allowed and not (active_channels & allowed):
                return (
                    f"The **{mod_name}** module is restricted to specific channels.\n"
                    f"Please use it in: {_format_mentions(allowed)}"
                )
            if denied and (active_channels & denied):
                return (
                    f"The **{mod_name}** module cannot be used in this channel.\n"
                    f"Please use an unrestricted channel."
                )
        return None

    @classmethod
    async def is_command_allowed(
        cls,
        bot: commands.Bot,
        guild_id: Optional[int],
        channel_id: Optional[int],
        command_name: str,
        parent_channel_id: Optional[int] = None,
        member: Optional[discord.Member] = None,
        category_id: Optional[int] = None,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """
        Evaluate whether a command may run under commandGate rules and its module's configGate.

        Rules are evaluated at every level (module, root command, full command); a disabled
        level always blocks, and a more specific rule can never re-enable a disabled parent.
        When the module's automatic features (configGate) are disabled, every command of the
        module except its setup command and its `config_gate_exempt` commands is blocked with a
        notice instead of a rejection.

        Returns:
            Tuple[is_allowed: bool, rejection_reason: Optional[str], notice: Optional[str]]
            (a blocked command carries either a rejection reason or a notice, never both)
        """
        if not guild_id:
            # DM or user-install execution context
            return True, None, None

        parts = command_name.lower().split()
        if not parts:
            return True, None, None

        root_cmd = parts[0]
        full_cmd = " ".join(parts)

        # Core safety commands are immune to disabling
        if root_cmd in CORE_COMMANDS:
            return True, None, None

        modules, cmd_rules = await cls.get_guild_rules(bot, guild_id)
        active_channels = {c for c in (channel_id, parent_channel_id, category_id) if c}

        # 1. Module level
        mod_key = COMMAND_TO_MODULE.get(root_cmd)
        if mod_key:
            reason = cls._check_module_rule(mod_key, modules, active_channels)
            if reason:
                return False, reason, None

        # 2. Command levels: root first, then the fully qualified command
        levels = [root_cmd] if full_cmd == root_cmd else [root_cmd, full_cmd]
        for label in levels:
            rule = cmd_rules.get(label)
            if rule is None:
                continue
            if not _rule_enabled(rule):
                return (
                    False,
                    f"The `/{label}` command has been disabled by server administrators.\n"
                    f"A server manager can enable it in `/dashboard` → Modules.",
                    None,
                )
            allowed, denied = _channel_ids(rule, "allowed_channels", "disallowed_channels")
            if active_channels:
                if allowed and not (active_channels & allowed):
                    return (
                        False,
                        f"The `/{label}` command is restricted to specific channels.\n"
                        f"Please use it in: {_format_mentions(allowed)}",
                        None,
                    )
                if denied and (active_channels & denied):
                    return (
                        False,
                        f"The `/{label}` command cannot be used in this channel.\n"
                        f"Please use it in an unrestricted channel.",
                        None,
                    )

        # 3. configGate: a disabled module blocks its commands, except the setup command
        if mod_key:
            mod_info = MODULE_CATALOG.get(mod_key, {})
            config_cmd = mod_info.get("config_command", "")
            registry = getattr(bot, "guild_registry", None)
            exempt = set(mod_info.get("config_gate_exempt", []))
            if mod_info.get("has_config_gate") and full_cmd != config_cmd and root_cmd not in exempt and registry:
                if not await registry.is_config_active(guild_id, mod_key):
                    notice_text = (
                        f"**{mod_info.get('name', mod_key)}** is disabled in this server, so this command can't be used right now.\n"
                        f"A server manager can enable it in `/dashboard` → Modules or with `/{config_cmd}`."
                    )
                    return False, None, notice_text

        return True, None, None

    @classmethod
    async def check_component(
        cls,
        bot: commands.Bot,
        interaction: discord.Interaction,
        module: str,
    ) -> Tuple[bool, Optional[str]]:
        """Apply a module's commandGate (enabled + channel rules) to a button/select interaction."""
        guild_id = interaction.guild_id
        if not guild_id:
            return True, None
        modules, _ = await cls.get_guild_rules(bot, guild_id)
        channel = interaction.channel
        parent = getattr(channel, "parent", None)
        active_channels = {
            c for c in (
                interaction.channel_id,
                getattr(channel, "parent_id", None),
                getattr(channel, "category_id", None) or getattr(parent, "category_id", None),
            ) if c
        }
        reason = cls._check_module_rule(module, modules, active_channels)
        return reason is None, reason

    @classmethod
    def get_catalog(cls) -> Dict[str, Dict[str, Any]]:
        """Return the complete module and command catalog."""
        return MODULE_CATALOG


async def send_gate_rejection(interaction: discord.Interaction, reason: str, title: str = "Command Restricted") -> None:
    """Reply to a blocked interaction with a public card ('Command Restricted', or 'Notice' for a disabled module)."""
    from utils.ui import COLOR_DEFAULT, create_v2_card_view

    view = create_v2_card_view(title=title, description=reason, accent_color=COLOR_DEFAULT)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(view=view)
        else:
            await interaction.response.send_message(view=view)
    except Exception as send_err:
        logger.debug(f"Could not deliver command gate rejection: {send_err}")


def blacklist_reason(interaction: discord.Interaction) -> Optional[str]:
    """Why a blacklisted user or server may not use buttons, selects and forms (None when they may).

    Slash commands get this from the tree check; components need it too, or a blacklisted user could keep
    entering giveaways, opening tickets and driving panels."""
    from config import config

    limiter = getattr(interaction.client, "rate_limiter", None)
    if limiter is None or interaction.user.id == config.OWNER_ID:
        return None
    if interaction.user.id in getattr(limiter, "blacklisted_users", {}):
        return "You're blocked from using Dexel."
    if interaction.guild_id and interaction.guild_id in getattr(limiter, "blacklisted_guilds", {}):
        return "Dexel is blocked in this server."
    return None


_component_gate_installed = False


def install_component_gate() -> None:
    """
    Run the owning module's commandGate before every view item callback, so disabling a
    module also freezes panels that were posted before it was disabled.
    """
    global _component_gate_installed
    if _component_gate_installed:
        return
    from discord.ui import view as view_mod

    base = getattr(view_mod, "BaseView", view_mod.View)
    original = base._scheduled_task

    async def gated_scheduled_task(self, item, interaction):  # type: ignore[no-untyped-def]
        # Shared views (e.g. utils.ui.SetupWizardView) declare their module; others resolve by package.
        module = getattr(self, "gate_module", None) or module_for_class(type(self))
        blocked = blacklist_reason(interaction)
        if blocked:
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(blocked, ephemeral=True)
            except Exception:
                pass
            return
        if module and interaction.guild_id:
            try:
                allowed, reason = await CommandGate.check_component(interaction.client, interaction, module)
            except Exception as e:
                logger.warning(f"Component gate check failed for {type(self).__name__}: {e}")
                allowed, reason = False, "This can't be checked right now. Try again in a moment."
            if not allowed:
                await send_gate_rejection(interaction, reason or "This module is currently disabled in this server.")
                return
        return await original(self, item, interaction)

    base._scheduled_task = gated_scheduled_task
    _component_gate_installed = True
