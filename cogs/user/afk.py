from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple, Literal
import discord
from discord import app_commands
from discord.ext import commands, tasks

from utils.members import resolve_member, resolve_members
from utils.modules.panel import send_result
from utils.permissions import check as perm_check
from utils.rate_limiter import command_cooldown
from utils.time_parser import parse_relative_time
from utils.ui import (
    COLOR_DEFAULT,
    COLOR_PREMIUM,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    format_card_header,
    icon_button,
    module_header,
)
from cogs.user.afk_ui import (
    AFKSetupPanel,
    AFKClearSelectView,
    AFKListView,
    AFKInboxView,
)

logger = logging.getLogger("dexel.afk")

REASON_PRESETS = [
    "Away from keyboard",
    "Studying",
    "Sleeping",
    "At Work",
    "Gaming",
    "Eating",
    "Stepped Away",
    "Coding",
    "In a Meeting",
    "Reading",
]

DURATION_PRESETS = [
    "15m",
    "30m",
    "1h",
    "2h",
    "4h",
    "8h",
    "12h",
    "1d",
    "3d",
    "1w",
    "30d",
]

MAX_AFK_DURATION = timedelta(days=30)


def format_duration(seconds: float) -> str:
    """Format total seconds into human readable duration (e.g. '2 hours, 15 minutes')."""
    total_seconds = int(seconds)
    if total_seconds < 60:
        return f"{total_seconds} seconds"
    
    minutes, secs = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)

    parts = []
    if days > 0:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours > 0:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes > 0 and days == 0:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")

    return ", ".join(parts) if parts else "1 minute"


def extract_snippet(content: str, max_chars: int = 50) -> str:
    """Extract a clean short snippet from a message around the first line or mention."""
    cleaned = re.sub(r"<@!?\d+>", "", content)  # Strip raw mention snowflakes
    cleaned = " ".join(cleaned.split())  # Normalize whitespace
    if not cleaned:
        return "*(Mentioned)*"
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
@app_commands.allowed_installs(guilds=True, users=True)
class AFK(commands.GroupCog, name="afk", description="AFK status and personal preferences"):
    """
    Advanced AFK system for Dexel.
    Allows users to set global or server-specific AFK statuses with auto-expiry,
    nickname modifications, 10s auto-deleting mention notifications, and DM mention inboxes.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        # In-memory cache mapping: user_id -> List[AFK_Entry_Dict]
        self._afk_cache: Dict[int, List[Dict[str, Any]]] = {}
        # Rate-limiting channel mention alerts: (channel_id, user_id) -> timestamp
        self._mention_rate_limit: Dict[Tuple[int, int], float] = {}
        self._cache_initialized = False

    async def cog_load(self) -> None:
        """Start the auto-expiry background task and initialize cache."""
        self.check_expired_afk.start()
        # Warmup cache in background
        asyncio.create_task(self._warmup_cache())

    async def cog_unload(self) -> None:
        """Stop background tasks when cog is unloaded."""
        self.check_expired_afk.cancel()

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    async def _warmup_cache(self) -> None:
        """Load all active AFK entries into memory for O(1) checks in on_message."""
        try:
            await self.bot.wait_until_ready()
            db = await self._get_db()
            if not db:
                return
            entries = await db.get_all_active_afk_entries()
            cache: Dict[int, List[Dict[str, Any]]] = {}
            for entry in entries:
                uid = entry["user_id"]
                if uid not in cache:
                    cache[uid] = []
                cache[uid].append(entry)
            self._afk_cache = cache
            self._cache_initialized = True
            logger.info(f"Loaded {len(entries)} active AFK sessions across {len(cache)} users.")
        except RuntimeError:
            pass
        except Exception as e:
            logger.error(f"Error warming up AFK cache: {e}", exc_info=True)

    # -------------------------------------------------------------------------
    # NICKNAME HELPERS
    # -------------------------------------------------------------------------
    async def _try_set_afk_nickname(self, member: discord.Member) -> Optional[str]:
        """Safely attempt to prefix [AFK] to member nickname with hierarchy checks."""
        try:
            guild = member.guild
            me = guild.me
            if not me or not me.guild_permissions.manage_nicknames:
                return None
            if me.top_role <= member.top_role or member.id == guild.owner_id:
                return None

            orig_name = member.display_name
            if orig_name.startswith("[AFK] "):
                return orig_name

            # Truncate to ensure [AFK] + name <= 32 chars
            new_name = f"[AFK] {orig_name[:26]}"
            await member.edit(nick=new_name, reason="Dexel AFK Status Set")
            return orig_name
        except (discord.Forbidden, discord.HTTPException):
            return None

    async def _restore_nicknames_for_row(self, row: Any, user_id: int) -> None:
        """Put back the nickname a cleared AFK row changed: its own server, or every server for a global AFK."""
        orig_nick = row.get("original_nickname")
        row_guild_id = row.get("guild_id") or 0
        if row_guild_id > 0:
            g = self.bot.get_guild(row_guild_id)
            if g:
                await self._try_restore_nickname(g, user_id, orig_nick)
        else:
            # Global AFK: the nickname may have been changed in any server; only "[AFK] ..." names are touched.
            for g in self.bot.guilds:
                await self._try_restore_nickname(g, user_id, orig_nick)

    async def _try_restore_nickname(self, guild: discord.Guild, user_id: int, original_name: Optional[str]) -> None:
        """Safely restore original member nickname."""
        try:
            me = guild.me
            if not me or not me.guild_permissions.manage_nicknames:
                return
            member = await resolve_member(guild, user_id)
            if not member or me.top_role <= member.top_role or member.id == guild.owner_id:
                return

            current_name = member.display_name
            if current_name.startswith("[AFK] "):
                target_nick = original_name if (original_name and not original_name.startswith("[AFK] ")) else None
                await member.edit(nick=target_nick, reason="Dexel AFK Cleared")
        except (discord.Forbidden, discord.HTTPException):
            pass

    # -------------------------------------------------------------------------
    # INBOX DELIVERY HELPER
    # -------------------------------------------------------------------------
    async def _deliver_mention_inbox(self, user_id: int, duration_away_str: str = "") -> None:
        """Fetch and deliver missed mentions to user DM if configured."""
        try:
            db = await self._get_db()
            if not db:
                return

            cfg = await db.get_afk_user_config(user_id)
            if not cfg.get("notify_on_clear", True):
                await db.clear_afk_mentions(user_id)
                return

            mentions = await db.clear_afk_mentions(user_id)
            if not mentions:
                return

            user = self.bot.get_user(user_id)
            if not user:
                try:
                    user = await self.bot.fetch_user(user_id)
                except Exception:
                    user = None

            if not user:
                return

            inbox_view = AFKInboxView(
                bot=self.bot,
                user_id=user_id,
                mentions=mentions,
                duration_away_str=duration_away_str,
            )
            # Silently catch closed DMs / blocked errors
            try:
                await user.send(view=inbox_view)
            except (discord.Forbidden, discord.HTTPException):
                pass
        except Exception as e:
            logger.error(f"Failed to deliver AFK mention inbox to user {user_id}: {e}", exc_info=True)

    # -------------------------------------------------------------------------
    # AUTOCOMPLETE
    # -------------------------------------------------------------------------
    @staticmethod
    def _custom_choice(current: str, prefix: str = "") -> app_commands.Choice[str]:
        val = current[:100]
        label = f'{prefix}"{val}"'
        if len(label) > 100:
            max_inner = 100 - len(prefix) - 3  # 2 quotes + ellipsis
            label = f'{prefix}"{val[:max_inner]}…"'
        return app_commands.Choice(name=label, value=val)

    async def _reason_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        choices = [
            app_commands.Choice(name=r, value=r)
            for r in REASON_PRESETS
            if current.lower() in r.lower()
        ]
        if current and current not in [c.value for c in choices]:
            choices.insert(0, self._custom_choice(current, prefix="Custom: "))
        return choices[:25]

    async def _duration_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        choices = [
            app_commands.Choice(name=d, value=d)
            for d in DURATION_PRESETS
            if current.lower() in d.lower()
        ]
        if current and current not in [c.value for c in choices]:
            choices.insert(0, self._custom_choice(current))
        return choices[:25]

    # =========================================================================
    # 1. PRIMARY COMMAND: /afk set [reason] [scope] [duration]
    # =========================================================================
    @app_commands.command(
        name="set",
        description="Set your AFK status with optional reason, scope, and duration (max 30 days).",
    )
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.autocomplete(reason=_reason_autocomplete, duration=_duration_autocomplete)
    @app_commands.describe(
        reason="Reason for going AFK (default: 'Away from keyboard')",
        scope="Global across all servers or Server-Only (default: Global)",
        duration="Optional duration to auto-expire (e.g. '30m', '2h', '1d', max 30 days)",
    )
    @command_cooldown(rate=1, per=5.0)
    async def afk_set_command(
        self,
        interaction: discord.Interaction,
        reason: Optional[str] = "Away from keyboard",
        scope: Optional[Literal["Global", "Server-Only"]] = "Global",
        duration: Optional[str] = None,
    ) -> None:
        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service is currently unavailable.", ephemeral=True)
            return

        user_id = interaction.user.id
        clean_reason = (reason or "Away from keyboard").strip()[:200]
        if interaction.guild_id:
            try:
                from utils.censor import get_cached_censor_mode, censor_text
                c_mode = get_cached_censor_mode(interaction.guild_id)
                if c_mode != "off":
                    clean_reason = censor_text(clean_reason, mode=c_mode)
            except Exception:
                pass
        is_global = (scope == "Global") or (interaction.guild is None)
        target_guild_id = None if is_global else interaction.guild_id

        # Parse duration
        expires_at: Optional[datetime] = None
        if duration:
            parsed_delta = parse_relative_time(duration)
            if not parsed_delta:
                # Check for month abbreviations like '1mo', '1month'
                clean_dur = duration.strip().lower()
                mo_match = re.match(r"^(\d+)\s*(?:mo|months?)$", clean_dur)
                if mo_match:
                    months_count = min(int(mo_match.group(1)), 1)
                    parsed_delta = timedelta(days=30 * months_count)

            if not parsed_delta:
                await interaction.response.send_message(
                    "❌ **Invalid duration format.** Use formats like `30m`, `2h`, `1d`, `1w`, or `30d` (max 30 days).",
                    ephemeral=True,
                )
                return

            if parsed_delta > MAX_AFK_DURATION:
                parsed_delta = MAX_AFK_DURATION

            expires_at = datetime.now(timezone.utc) + parsed_delta

        # Fetch user config for auto-nick
        user_cfg = await db.get_afk_user_config(user_id)
        original_nick: Optional[str] = None

        if user_cfg.get("nick_change", True) and isinstance(interaction.user, discord.Member):
            original_nick = await self._try_set_afk_nickname(interaction.user)

        # Save to DB
        await db.set_afk_user(
            user_id=user_id,
            guild_id=target_guild_id,
            reason=clean_reason,
            original_nickname=original_nick,
            is_global=is_global,
            expires_at=expires_at,
        )

        # Update in-memory cache
        entry = {
            "user_id": user_id,
            "guild_id": 0 if is_global else target_guild_id,
            "reason": clean_reason,
            "since": datetime.now(timezone.utc),
            "original_nickname": original_nick,
            "is_global": is_global,
            "expires_at": expires_at,
        }
        if user_id not in self._afk_cache:
            self._afk_cache[user_id] = []
        
        # Replace or append
        self._afk_cache[user_id] = [
            e for e in self._afk_cache[user_id]
            if not ((is_global and (e.get("is_global") or e.get("guild_id") == 0)) or (not is_global and e.get("guild_id") == target_guild_id))
        ]
        self._afk_cache[user_id].append(entry)

        # Build Components V2 confirmation card
        view = ModernV2LayoutView(timeout=120)
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(module_header(
            "AFK Status Activated", "afk",
            "**You are now AFK.** Send any message to clear it."))

        scope_label = "Global (All Mutual Servers)" if is_global else f"Server-Only ({interaction.guild.name if interaction.guild else 'This Server'})"
        now_ts = int(time.time())
        expires_str = f"\n{EMOJI_REPLY} **Auto-Expires**: <t:{int(expires_at.timestamp())}:R>" if expires_at else ""

        body = (
            f"{EMOJI_REPLYCONT} **Reason**: *\"{clean_reason}\"*\n"
            f"{EMOJI_REPLYCONT} **Scope**: `{scope_label}`\n"
            f"{EMOJI_REPLY if not expires_at else EMOJI_REPLYCONT} **Started**: <t:{now_ts}:R>"
            f"{expires_str}"
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator(visible=True))

        # Quick action buttons
        row = discord.ui.ActionRow()

        clear_btn = icon_button("Clear AFK", "close", discord.ButtonStyle.secondary)
        async def _quick_clear(btn_inter: discord.Interaction) -> None:
            if btn_inter.user.id != user_id:
                await btn_inter.response.send_message("Only the AFK user can use this button.", ephemeral=True)
                return
            await self._execute_clear(btn_inter, user_id, target_guild_id, clear_all=is_global)
        clear_btn.callback = _quick_clear
        row.add_item(clear_btn)

        cfg_btn = icon_button("Settings", "settings", discord.ButtonStyle.secondary)
        async def _quick_cfg(btn_inter: discord.Interaction) -> None:
            if btn_inter.user.id != user_id:
                await btn_inter.response.send_message("Only the AFK user can use this button.", ephemeral=True)
                return
            await AFKSetupPanel.open(btn_inter, self.bot, page="personal")
        cfg_btn.callback = _quick_cfg
        row.add_item(cfg_btn)

        container.add_item(row)
        view.add_item(container)

        await interaction.response.send_message(view=view)

    # =========================================================================
    # 2. COMMAND: /afk clear
    # =========================================================================
    @app_commands.command(
        name="clear",
        description="Clear your active AFK status across servers or in this server.",
    )
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @command_cooldown(rate=1, per=3.0)
    async def afk_clear_command(self, interaction: discord.Interaction) -> None:
        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service is currently unavailable.", ephemeral=True)
            return

        user_id = interaction.user.id
        entries = await db.get_afk_entries_for_user(user_id)

        if not entries:
            await interaction.response.send_message("You are not currently marked as AFK.", ephemeral=True)
            return

        # If user has multiple server entries or is in DM and has server-only sessions, show select view
        if len(entries) > 1 and interaction.guild is None:
            async def _on_select_clear(select_inter: discord.Interaction, sel_guild_id: Optional[int], clear_all: bool) -> None:
                await self._execute_clear(select_inter, user_id, sel_guild_id, clear_all=clear_all)

            view = AFKClearSelectView(self.bot, user_id, entries, _on_select_clear)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Direct clear for single entry or in-guild invocation
        target_guild_id = interaction.guild_id if (interaction.guild and not entries[0].get("is_global")) else None
        clear_all = entries[0].get("is_global", True) or (interaction.guild is None)
        await self._execute_clear(interaction, user_id, target_guild_id, clear_all=clear_all)

    async def _execute_clear(
        self,
        interaction: discord.Interaction,
        user_id: int,
        guild_id: Optional[int],
        clear_all: bool = False,
    ) -> None:
        """Core execution for clearing AFK, restoring nickname, and DMing inbox."""
        db = await self._get_db()
        if not db:
            if not interaction.response.is_done():
                await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        deleted_rows = await db.clear_afk_user(user_id, guild_id, clear_all=clear_all)

        # Update cache
        if clear_all:
            self._afk_cache.pop(user_id, None)
        else:
            remaining = [
                e for e in self._afk_cache.get(user_id, [])
                if not (guild_id and e.get("guild_id") == guild_id)
            ]
            if remaining:
                self._afk_cache[user_id] = remaining
            else:
                self._afk_cache.pop(user_id, None)

        # Restore nicknames
        duration_str = ""
        for row in deleted_rows:
            orig_nick = row.get("original_nickname")
            row_guild_id = row.get("guild_id", 0)
            since_dt = row.get("since")
            if since_dt:
                away_secs = (datetime.now(timezone.utc) - since_dt.replace(tzinfo=timezone.utc)).total_seconds()
                duration_str = format_duration(away_secs)

            await self._restore_nicknames_for_row(row, user_id)

        # Deliver DM inbox
        await self._deliver_mention_inbox(user_id, duration_away_str=duration_str)

        msg = f"✨ **Welcome back!** Cleared your AFK status{f' (away for {duration_str})' if duration_str else ''}."
        if not interaction.response.is_done():
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await interaction.followup.send(msg, ephemeral=True)

    # =========================================================================
    # 3. COMMAND: /afk setup
    # =========================================================================
    @app_commands.command(
        name="setup",
        description="Set up AFK for this server and your own AFK preferences",
    )
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @command_cooldown(rate=1, per=3.0)
    async def afk_setup_cmd(self, interaction: discord.Interaction) -> None:
        """Opens the AFK panel (public): server switch for admins, Your settings for everyone."""
        if not await self._get_db():
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await AFKSetupPanel.open(interaction, self.bot)

    # =========================================================================
    # 4. COMMAND: /afk status [user]
    # =========================================================================
    @app_commands.command(
        name="status",
        description="Check your AFK status and pending mentions, or check another user's status.",
    )
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.describe(user="The user whose AFK status you want to check (default: yourself)")
    @command_cooldown(rate=1, per=3.0)
    async def afk_status_command(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.User] = None,
    ) -> None:
        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service is currently unavailable.", ephemeral=True)
            return

        target_user = user or interaction.user
        is_self = (target_user.id == interaction.user.id)

        entries = await db.get_afk_entries_for_user(target_user.id)

        container = discord.ui.Container()
        title = f"AFK Status — {target_user.display_name}"

        if not entries:
            container.add_item(discord.ui.TextDisplay(format_card_header(title)))
            container.add_item(
                discord.ui.TextDisplay(
                    f"{'You are' if is_self else f'**{target_user.display_name}** is'} not currently marked as AFK."
                )
            )
            container.add_item(discord.ui.Separator(visible=True))
            view = ModernV2LayoutView(timeout=60)
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        container.add_item(discord.ui.TextDisplay(format_card_header(title)))

        if is_self:
            # Self view: Show all active AFK sessions + mention inbox count
            mentions = await db.get_afk_mentions(target_user.id)
            mentions_count = len(mentions)

            lines = []
            for i, entry in enumerate(entries):
                reason = entry.get("reason") or "Away from keyboard"
                since_dt = entry.get("since")
                since_ts = int(since_dt.timestamp()) if since_dt else 0
                is_glob = entry.get("is_global")
                scope_str = "Global (All Servers)" if is_glob else f"Server ({entry.get('guild_id')})"

                expires_at = entry.get("expires_at")
                exp_str = f" • Auto-expires <t:{int(expires_at.timestamp())}:R>" if expires_at else ""

                prefix = EMOJI_REPLY if i == len(entries) - 1 else EMOJI_REPLYCONT
                lines.append(
                    f"{prefix} **Scope**: `{scope_str}`\n"
                    f"  Reason: *\"{reason}\"*\n"
                    f"  Started: <t:{since_ts}:R>{exp_str}"
                )

            body = (
                f"**Active Sessions** ({len(entries)}):\n"
                + "\n".join(lines)
                + f"\n\n{EMOJI_REPLY} **Pending Mentions in Inbox**: `{mentions_count} pings`"
            )
            container.add_item(discord.ui.TextDisplay(body))
        else:
            # Other user view: Show their status for current server / global
            current_guild_id = interaction.guild_id or 0
            matching_entry = next(
                (e for e in entries if e.get("is_global") or e.get("guild_id") == current_guild_id),
                None,
            )

            if matching_entry:
                reason = matching_entry.get("reason") or "Away from keyboard"
                since_dt = matching_entry.get("since")
                since_ts = int(since_dt.timestamp()) if since_dt else 0
                is_glob = matching_entry.get("is_global")
                scope_str = "Global" if is_glob else "Server-Only"

                expires_at = matching_entry.get("expires_at")
                exp_str = f"\n{EMOJI_REPLY} **Auto-Expires**: <t:{int(expires_at.timestamp())}:R>" if expires_at else ""

                body = (
                    f"**Status**: `AFK` ({scope_str})\n\n"
                    f"{EMOJI_REPLYCONT} **Reason**: *\"{reason}\"*\n"
                    f"{EMOJI_REPLY if not expires_at else EMOJI_REPLYCONT} **Away Since**: <t:{since_ts}:R>"
                    f"{exp_str}"
                )
                container.add_item(discord.ui.TextDisplay(body))
            else:
                container.add_item(
                    discord.ui.TextDisplay(f"**{target_user.display_name}** is not AFK in this server.")
                )

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Status is refreshed in real time."))
        view = ModernV2LayoutView(timeout=60)
        view.add_item(container)

        await interaction.response.send_message(view=view, ephemeral=True)

    # =========================================================================
    # 5. COMMAND: /afk list
    # =========================================================================
    @app_commands.command(
        name="list",
        description="List all members currently marked as AFK in this server.",
    )
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @command_cooldown(rate=1, per=5.0)
    async def afk_list_command(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return

        db = await self._get_db()
        if not db:
            await interaction.response.send_message("Database service is currently unavailable.", ephemeral=True)
            return

        entries = await db.get_guild_afk_entries(interaction.guild.id)
        # Filter only entries where the user is still a member of the guild
        present = await resolve_members(interaction.guild, [e["user_id"] for e in entries])
        guild_entries = [e for e in entries if int(e["user_id"]) in present]

        view = AFKListView(self.bot, interaction.guild, guild_entries, interaction.user.id)
        await interaction.response.send_message(view=view)

    # =========================================================================
    # EVENT LISTENER: on_message
    # =========================================================================
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Handle auto-clearing when AFK user speaks, and 10s mention notices when pinged."""
        if message.author.bot:
            return

        db = await self._get_db()
        if not db:
            return

        author_id = message.author.id
        guild_id = message.guild.id if message.guild else None

        if guild_id and getattr(self.bot, "guild_registry", None):
            if not await self.bot.guild_registry.is_config_active(guild_id, "user"):
                return

        # ---------------------------------------------------------------------
        # 1. Check if the message AUTHOR is AFK -> Auto-Clear
        # ---------------------------------------------------------------------
        if author_id in self._afk_cache:
            user_entries = self._afk_cache[author_id]
            # Match entry if global or if server matches this guild
            matching = [
                e for e in user_entries
                if e.get("is_global") or (guild_id and e.get("guild_id") == guild_id)
            ]

            if matching:
                first_entry = matching[0]
                is_global = first_entry.get("is_global", True)
                since_dt = first_entry.get("since")
                duration_str = ""
                if since_dt:
                    away_secs = (datetime.now(timezone.utc) - since_dt.replace(tzinfo=timezone.utc)).total_seconds()
                    duration_str = format_duration(away_secs)

                # Delete from DB
                deleted_rows = await db.clear_afk_user(author_id, guild_id if not is_global else None, clear_all=is_global)

                # Update memory cache
                if is_global:
                    self._afk_cache.pop(author_id, None)
                else:
                    remaining = [e for e in self._afk_cache.get(author_id, []) if e.get("guild_id") != guild_id]
                    if remaining:
                        self._afk_cache[author_id] = remaining
                    else:
                        self._afk_cache.pop(author_id, None)

                # Restore nickname
                for row in deleted_rows:
                    await self._restore_nicknames_for_row(row, author_id)

                # Deliver DM inbox
                await self._deliver_mention_inbox(author_id, duration_away_str=duration_str)

                # Send temporary welcome back note in channel (auto-delete after 6s)
                try:
                    welcome_text = f"✨ **Welcome back, {message.author.mention}!** Removed your AFK status{f' *(away for {duration_str})*' if duration_str else ''}."
                    await message.channel.send(welcome_text, delete_after=6.0)
                except (discord.Forbidden, discord.HTTPException):
                    pass

        # ---------------------------------------------------------------------
        # 2. Check if message MENTIONS any AFK users
        # ---------------------------------------------------------------------
        if not message.guild or not message.mentions:
            return

        # Filter mentions: exclude self-mentions, bots, and check AFK cache
        mentioned_afk: List[Tuple[discord.Member, Dict[str, Any]]] = []
        for user in message.mentions:
            if user.id == author_id or user.bot:
                continue
            if user.id in self._afk_cache:
                for entry in self._afk_cache.get(user.id, []):
                    if entry.get("is_global") or entry.get("guild_id") == guild_id:
                        mentioned_afk.append((user, entry))
                        break

        if not mentioned_afk:
            return

        # Extract message snippet
        snippet = extract_snippet(message.content, max_chars=60)
        jump_url = message.jump_url
        now = time.monotonic()

        users_to_notify: List[Tuple[discord.Member, Dict[str, Any], Optional[str]]] = []

        for member, entry in mentioned_afk:
            # 1. Log mention to database (only from channels the AFK member can read: the snippet is DMed later)
            perms = message.channel.permissions_for(member) if hasattr(message.channel, "permissions_for") else None
            if perms is not None and not (perms.view_channel and perms.read_message_history):
                continue
            try:
                await db.log_afk_mention(
                    user_id=member.id,
                    guild_id=message.guild.id,
                    channel_id=message.channel.id,
                    message_id=message.id,
                    author_id=message.author.id,
                    author_name=message.author.display_name,
                    jump_url=jump_url,
                    content_snippet=snippet,
                )
            except Exception as e:
                logger.error(f"Failed to log AFK mention for user {member.id}: {e}")

            # 2. Rate-limit check for in-channel alert (15s cooldown per user per channel)
            rate_key = (message.channel.id, member.id)
            last_alert = self._mention_rate_limit.get(rate_key, 0.0)
            if now - last_alert >= 15.0:
                self._mention_rate_limit[rate_key] = now
                user_cfg = await db.get_afk_user_config(member.id)
                custom_title = user_cfg.get("embed_title")
                users_to_notify.append((member, entry, custom_title))

        if not users_to_notify:
            return

        # Build combined 10s auto-deleting response
        try:
            if len(users_to_notify) == 1:
                member, entry, custom_title = users_to_notify[0]
                reason = entry.get("reason") or "Away from keyboard"
                since_dt = entry.get("since")
                since_ts = int(since_dt.timestamp()) if since_dt else int(time.time())

                if custom_title:
                    title_formatted = custom_title.replace("{user}", member.display_name)
                    alert_text = f"💤 **{title_formatted}**\n*\"{reason}\"* • <t:{since_ts}:R>"
                else:
                    alert_text = f"💤 **{member.display_name}** is currently AFK: *\"{reason}\"* (<t:{since_ts}:R>)"
            else:
                lines = []
                for i, (member, entry, custom_title) in enumerate(users_to_notify):
                    reason = entry.get("reason") or "Away from keyboard"
                    since_dt = entry.get("since")
                    since_ts = int(since_dt.timestamp()) if since_dt else int(time.time())
                    prefix = EMOJI_REPLY if i == len(users_to_notify) - 1 else EMOJI_REPLYCONT
                    lines.append(f"{prefix} **{member.display_name}**: *\"{reason}\"* (<t:{since_ts}:R>)")

                alert_text = "💤 **AFK Notice**\n" + "\n".join(lines)

            if message.guild:
                try:
                    from utils.censor import get_cached_censor_mode, censor_text
                    c_mode = get_cached_censor_mode(message.guild.id)
                    if c_mode != "off":
                        alert_text = censor_text(alert_text, mode=c_mode)
                except Exception:
                    pass

            await message.channel.send(alert_text, delete_after=10.0)
        except (discord.Forbidden, discord.HTTPException):
            pass

    # =========================================================================
    # BACKGROUND TASK: Auto-Expiry Sweeper (every 60s)
    # =========================================================================
    @tasks.loop(seconds=60.0)
    async def check_expired_afk(self) -> None:
        """Background sweeper to expire timed AFKs, restore nicknames, and DM inbox."""
        try:
            db = await self._get_db()
            if not db:
                return

            expired_entries = await db.get_and_clear_expired_afk_entries()
            if not expired_entries:
                return

            logger.info(f"Sweeping {len(expired_entries)} expired AFK sessions.")

            for entry in expired_entries:
                user_id = entry["user_id"]
                orig_nick = entry.get("original_nickname")
                guild_id = entry.get("guild_id", 0)
                is_global = entry.get("is_global", True)
                since_dt = entry.get("since")

                duration_str = ""
                if since_dt:
                    away_secs = (datetime.now(timezone.utc) - since_dt.replace(tzinfo=timezone.utc)).total_seconds()
                    duration_str = format_duration(away_secs)

                # Clean memory cache
                if is_global:
                    self._afk_cache.pop(user_id, None)
                else:
                    remaining = [e for e in self._afk_cache.get(user_id, []) if e.get("guild_id") != guild_id]
                    if remaining:
                        self._afk_cache[user_id] = remaining
                    else:
                        self._afk_cache.pop(user_id, None)

                # Restore nickname
                if guild_id and guild_id > 0:
                    g = self.bot.get_guild(guild_id)
                    if g:
                        await self._try_restore_nickname(g, user_id, orig_nick)
                elif is_global:
                    # _try_restore_nickname looks the member up itself and skips servers they aren't in.
                    for g in self.bot.guilds:
                        await self._try_restore_nickname(g, user_id, orig_nick)

                # Deliver DM inbox
                await self._deliver_mention_inbox(user_id, duration_away_str=duration_str)

        except Exception as e:
            logger.error(f"Error during AFK auto-expiry background sweep: {e}", exc_info=True)

    @check_expired_afk.before_loop
    async def before_check_expired_afk(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    """Register the AFK Cog."""
    await bot.add_cog(AFK(bot))
