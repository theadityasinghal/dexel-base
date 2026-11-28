from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
import zoneinfo
import asyncpg

import discord
from discord import app_commands
from discord.ext import commands, tasks
from utils.rate_limiter import command_cooldown
import hyperparams

from utils.db import DatabaseManager
from utils.time_parser import (
    COMMON_TIMEZONES,
    validate_timezone,
    get_user_zone,
    parse_time_input,
)
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
    format_card_header,
)

logger = logging.getLogger("dexel.reminders")

REMINDER_CATEGORIES: Tuple[str, ...] = ("general", "work", "study", "health", "gaming", "personal")
MAX_REMINDER_LEN = 1000
REMINDER_LIMIT = hyperparams.REMINDERS_MAX_PER_USER
REMINDER_LIMIT_TEXT = f"All {REMINDER_LIMIT} active reminders are in use. Cancel or finish some with /remind list."


# --- VIEW: REMINDER ALERT ACTIONS (SNOOZE / DISMISS) ---
class ReminderAlertView(ModernV2LayoutView):
    """Modern Components V2 action buttons attached to triggered reminder notifications."""

    def __init__(
        self,
        bot: commands.Bot,
        reminder_id: int,
        user_id: int,
        category: str = "general",
        message_text: str = "",
        original_ts: int = 0,
        guild_id: Optional[int] = None,
    ):
        super().__init__(timeout=86400)
        self.bot = bot
        self.reminder_id = reminder_id
        self.user_id = user_id
        self.category = category
        self.message_text = message_text
        self.original_ts = original_ts
        self.guild_id = guild_id
        self._build_layout()

    def _build_layout(self, status_msg: Optional[str] = None) -> None:
        self.clear_items()
        container = discord.ui.Container()

        container.add_item(discord.ui.TextDisplay(format_card_header("Reminder Alert")))

        msg_display = self.message_text
        if self.guild_id:
            try:
                from utils.censor import get_cached_censor_mode, censor_text
                c_mode = get_cached_censor_mode(self.guild_id)
                if c_mode != "off":
                    msg_display = censor_text(msg_display, mode=c_mode)
            except Exception:
                pass

        body = (
            f"**Category**: `[{self.category.upper()}]`\n"
            f"**Message**: {msg_display}\n\n"
            f"{EMOJI_REPLY} **Scheduled For**: <t:{self.original_ts}:F> (<t:{self.original_ts}:R>)"
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator(visible=True))

        if status_msg:
            container.add_item(discord.ui.TextDisplay(f"-# {status_msg}"))
        else:
            row = discord.ui.ActionRow()

            s5 = discord.ui.Button(label="Snooze 5m", style=discord.ButtonStyle.secondary)
            s5.callback = lambda i: self._handle_snooze(i, timedelta(minutes=5), "5 minutes")
            row.add_item(s5)

            s15 = discord.ui.Button(label="Snooze 15m", style=discord.ButtonStyle.secondary)
            s15.callback = lambda i: self._handle_snooze(i, timedelta(minutes=15), "15 minutes")
            row.add_item(s15)

            s1h = discord.ui.Button(label="Snooze 1h", style=discord.ButtonStyle.secondary)
            s1h.callback = lambda i: self._handle_snooze(i, timedelta(hours=1), "1 hour")
            row.add_item(s1h)

            dis = discord.ui.Button(label="Dismiss", style=discord.ButtonStyle.primary)
            dis.callback = self._handle_dismiss
            row.add_item(dis)

            container.add_item(row)
            container.add_item(discord.ui.TextDisplay(f"-# Reminder ID: #{self.reminder_id} • Use action buttons to snooze"))

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the recipient of this reminder can use these action buttons.", ephemeral=True)
            return False
        return True

    async def _handle_snooze(self, interaction: discord.Interaction, snooze_delta: timedelta, label: str) -> None:
        await interaction.response.defer()
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        new_ends_at = datetime.now(timezone.utc) + snooze_delta
        await db.reschedule_reminder(self.reminder_id, new_ends_at, new_status="active")

        ts = int(new_ends_at.timestamp())
        self._build_layout(f"**[SNOOZED {label.upper()}]** Rescheduled for <t:{ts}:F> (<t:{ts}:R>)")
        self.stop()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            pass

    async def _handle_dismiss(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self._build_layout("**[DISMISSED]** Reminder acknowledged.")
        self.stop()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            pass


# --- VIEW: REMINDER DASHBOARD / PAGINATION ---
class ReminderListView(ModernV2LayoutView):
    """Interactive Components V2 paginated dashboard for viewing and managing user reminders."""

    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        user_name: str,
        user_tz: str,
        status_filter: Optional[str] = "active",
        page: int = 0,
        page_size: int = 4,
    ):
        super().__init__(timeout=600)
        self.bot = bot
        self.user_id = user_id
        self.user_name = user_name
        self.user_tz = user_tz
        self.status_filter = status_filter
        self.page = page
        self.page_size = page_size
        self.total_count = 0
        self.reminders: List[asyncpg.Record] = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the command caller can use this dashboard.", ephemeral=True)
            return False
        return True

    async def load_data(self) -> None:
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        self.total_count = await db.get_total_reminders_count_by_user(
            self.user_id,
            status=self.status_filter,
        )
        max_page = max(0, (self.total_count - 1) // self.page_size)
        if self.page > max_page:
            self.page = max_page

        offset = self.page * self.page_size
        self.reminders = await db.get_reminders_by_user(
            self.user_id,
            status=self.status_filter,
            limit=self.page_size,
            offset=offset,
        )
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container()

        filter_label = "Active Reminders"
        if self.status_filter == "completed":
            filter_label = "Completed / Past Reminders"
        elif self.status_filter == "canceled":
            filter_label = "Canceled Reminders"
        elif self.status_filter is None:
            filter_label = "All Reminders"

        container.add_item(discord.ui.TextDisplay(format_card_header("Reminder Dashboard")))
        container.add_item(
            discord.ui.TextDisplay(
                f"**User**: `{self.user_name}` • **Timezone**: `{self.user_tz}`\n"
                f"**Viewing**: {filter_label} ({self.total_count} total)"
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Status Filter Row
        filter_row = discord.ui.ActionRow()
        filter_select = discord.ui.Select(
            placeholder="Filter reminders by status...",
            options=[
                discord.SelectOption(label="Active Reminders", value="active", description="Show pending active reminders", default=self.status_filter == "active"),
                discord.SelectOption(label="Past / Completed Reminders", value="completed", description="Show completed reminder history", default=self.status_filter == "completed"),
                discord.SelectOption(label="Canceled Reminders", value="canceled", description="Show canceled reminders", default=self.status_filter == "canceled"),
                discord.SelectOption(label="All Reminders", value="all", description="Show all recorded reminders", default=self.status_filter is None),
            ],
        )
        filter_select.callback = self._on_filter_select
        filter_row.add_item(filter_select)
        container.add_item(filter_row)

        # Content List
        if not self.reminders:
            container.add_item(discord.ui.TextDisplay("*No reminders matching the selected filter.*"))
        else:
            lines = []
            for r in self.reminders:
                r_id = r["reminder_id"]
                msg = r["message"]
                if len(msg) > 120:
                    msg = msg[:117] + "..."
                cat = (r.get("category") or "general").upper()
                status = (r.get("status") or "active").upper()

                ends_at = r["ends_at"]
                if ends_at.tzinfo is None:
                    ends_at = ends_at.replace(tzinfo=timezone.utc)
                ts = int(ends_at.timestamp())

                target_str = "Direct Message"
                if r.get("channel_id"):
                    target_str = f"<#{r['channel_id']}>"

                lines.append(
                    f"**ID: #{r_id}** • `[{status}]` `[{cat}]`\n"
                    f"{EMOJI_REPLYCONT} **Message**: {msg}\n"
                    f"{EMOJI_REPLYCONT} **Due**: <t:{ts}:F> (<t:{ts}:R>)\n"
                    f"{EMOJI_REPLY} **Target**: {target_str}"
                )
            container.add_item(discord.ui.TextDisplay("\n\n".join(lines)))

        container.add_item(discord.ui.Separator(visible=True))

        # Cancel Select Row (if any active on this page)
        active_items = [r for r in self.reminders if r["status"] == "active"]
        if active_items:
            cancel_row = discord.ui.ActionRow()
            cancel_options = []
            for r in active_items:
                msg_preview = r["message"][:35] + "..." if len(r["message"]) > 35 else r["message"]
                cancel_options.append(
                    discord.SelectOption(
                        label=f"Cancel ID: #{r['reminder_id']}",
                        description=msg_preview,
                        value=str(r["reminder_id"]),
                    )
                )
            cancel_select = discord.ui.Select(
                placeholder="Select a reminder from this page to cancel...",
                options=cancel_options,
            )
            cancel_select.callback = self._on_cancel_select
            cancel_row.add_item(cancel_select)
            container.add_item(cancel_row)

        # Pagination Buttons
        max_page = max(0, (self.total_count - 1) // self.page_size)
        btn_row = discord.ui.ActionRow()

        prev_btn = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, disabled=self.page <= 0)
        prev_btn.callback = self._on_prev
        btn_row.add_item(prev_btn)

        page_btn = discord.ui.Button(label=f"Page {self.page + 1} / {max(1, max_page + 1)}", style=discord.ButtonStyle.secondary, disabled=True)
        btn_row.add_item(page_btn)

        next_btn = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, disabled=self.page >= max_page)
        next_btn.callback = self._on_next
        btn_row.add_item(next_btn)

        close_btn = discord.ui.Button(label="Close", style=discord.ButtonStyle.danger)
        close_btn.callback = self._on_close
        btn_row.add_item(close_btn)

        container.add_item(btn_row)
        self.add_item(container)

    async def _on_filter_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        data = interaction.data if isinstance(interaction.data, dict) else {}
        val = data.get("values", ["active"])[0]

        if val == "active":
            self.status_filter = "active"
        elif val == "completed":
            self.status_filter = "completed"
        elif val == "canceled":
            self.status_filter = "canceled"
        elif val == "all":
            self.status_filter = None

        self.page = 0
        await self.load_data()
        await interaction.edit_original_response(view=self)

    async def _on_cancel_select(self, interaction: discord.Interaction) -> None:
        data = interaction.data if isinstance(interaction.data, dict) else {}
        val = data.get("values", [""])[0]
        if not val:
            await interaction.response.send_message("No valid reminder selected.", ephemeral=True)
            return

        await interaction.response.defer()
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        reminder_id = int(val)
        cog = self.bot.get_cog("Reminders")
        if cog is None:
            await interaction.followup.send("Reminders aren't loaded right now. Try again in a moment.", ephemeral=True)
            return
        success, msg = await cog.cancel_for(self.user_id, reminder_id)
        if success:
            await self.load_data()
            await interaction.edit_original_response(view=self)
            await interaction.followup.send(f"**[CANCELED]** {msg}", ephemeral=True)
        else:
            await interaction.followup.send(f"**[ERROR]** {msg}", ephemeral=True)

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.page > 0:
            self.page -= 1
            await self.load_data()
            await interaction.edit_original_response(view=self)

    async def _on_next(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        max_page = max(0, (self.total_count - 1) // self.page_size)
        if self.page < max_page:
            self.page += 1
            await self.load_data()
            await interaction.edit_original_response(view=self)

    async def _on_close(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        for item in self.walk_components():
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await interaction.edit_original_response(view=self)


# --- COG: REMINDERS & TIMEZONE ---
class Reminders(commands.Cog):
    """Feature-rich, emoji-free reminder management system."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.reminder_check_loop.start()

    def cog_unload(self) -> None:
        self.reminder_check_loop.cancel()

    def _get_db(self) -> Optional[DatabaseManager]:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            db = DatabaseManager(self.bot.db_pool)
        return db

    # --- SERVICES (shared by the slash commands and the list view) ---
    async def create_for(
        self,
        user: Any,
        guild: Optional[discord.Guild],
        channel: Optional[Any],
        time_str: str,
        message: str,
        category: str = "general",
        *,
        dry_run: bool = False,
    ) -> Tuple[bool, str, Optional[int]]:
        """Validate and schedule a reminder for ``user``. Returns (ok, message, reminder_id).

        ``dry_run`` runs every check without saving (the AI uses it before staging).
        """
        db = self._get_db()
        if not db:
            return False, "Database service unavailable.", None

        clean_message = (message or "").strip()
        if not clean_message:
            return False, "Reminder message cannot be empty.", None
        if len(clean_message) > MAX_REMINDER_LEN:
            return False, f"Reminder message cannot be longer than {MAX_REMINDER_LEN:,} characters.", None
        cat_val = (category or "general").strip().lower()
        if cat_val not in REMINDER_CATEGORIES:
            return False, f"Category must be one of: {', '.join(REMINDER_CATEGORIES)}.", None

        # A target channel must be in this server and somewhere the user can post themselves.
        if channel is not None:
            ch_guild = getattr(channel, "guild", None)
            if guild is None or ch_guild is None or ch_guild.id != guild.id:
                return False, "Pick a channel in this server, or leave it empty to get a DM.", None
            member = user if getattr(user, "guild", None) is not None and user.guild.id == guild.id else guild.get_member(user.id)  # cache-ok: command author
            try:
                perms = channel.permissions_for(member) if member is not None else None
            except Exception:
                perms = None
            if perms is None or not (perms.view_channel and perms.send_messages):
                return False, f"You can't send messages in #{getattr(channel, 'name', 'that channel')}, so the reminder can't go there.", None

        active_count = await db.get_active_reminder_count(user.id)
        if active_count >= REMINDER_LIMIT:
            return False, REMINDER_LIMIT_TEXT, None

        user_tz_name = await db.get_user_timezone(user.id)
        parsed_target_utc = parse_time_input(time_str or "", tz_name=user_tz_name)
        if not parsed_target_utc:
            return False, (
                f"Couldn't understand the time '{(time_str or '')[:50]}'. Try 10m, 2h30m, 1d, 18:00, 3:30pm, "
                f"tomorrow 9am or 2026-08-25 15:30. Your timezone is {user_tz_name} (change it with /settings)."
            ), None
        if parsed_target_utc <= datetime.now(timezone.utc):
            return False, "The reminder time must be in the future.", None
        if dry_run:
            return True, "OK", None

        reminder_id = await db.create_reminder(
            user_id=user.id,
            guild_id=guild.id if guild is not None else None,
            channel_id=channel.id if channel is not None else None,
            message=clean_message,
            ends_at=parsed_target_utc,
            recurrence=None,
            category=cat_val,
        )
        ts = int(parsed_target_utc.timestamp())
        target = f"#{channel.name}" if channel is not None else "your DMs"
        return True, f"Reminder #{reminder_id} set for <t:{ts}:F> (<t:{ts}:R>) in {target}.", reminder_id

    async def cancel_for(self, user_id: int, reminder_id: int) -> Tuple[bool, str]:
        """Cancel one of ``user_id``'s active reminders."""
        db = self._get_db()
        if not db:
            return False, "Database service unavailable."
        rec = await db.get_reminder(int(reminder_id))
        if not rec or int(rec["user_id"]) != int(user_id):
            return False, f"Could not find a reminder with ID #{reminder_id} belonging to you."
        if rec["status"] != "active":
            return False, f"Reminder #{reminder_id} is already {rec['status']}."
        if not await db.delete_reminder(int(reminder_id), user_id=int(user_id)):
            return False, f"Could not cancel reminder #{reminder_id}."
        return True, f"Reminder #{reminder_id} has been canceled."

    # --- AUTOCOMPLETES ---
    async def active_reminder_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[int]]:
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            db = DatabaseManager(self.bot.db_pool)
        if not db:
            return []

        reminders = await db.get_reminders_by_user(interaction.user.id, status="active", limit=25)
        current_clean = current.strip().lower()

        choices = []
        for r in reminders:
            r_id = r["reminder_id"]
            msg = r["message"]
            label = f"#{r_id} - {msg[:40]}"
            if not current_clean or current_clean in label.lower() or current_clean == str(r_id):
                choices.append(app_commands.Choice(name=label, value=r_id))
        return choices[:25]

    # --- REMINDER COMMANDS ---
    remind_group = app_commands.Group(
        name="remind",
        description="Create, list, and manage your reminders",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
    )

    @remind_group.command(name="create", description="Schedule a new reminder")
    @command_cooldown(1, 3.0)
    @app_commands.describe(
        time="When to remind (e.g. 10m, 2h30m, 1d, 18:00, tomorrow 9am, 2026-08-25 15:30)",
        message="The reminder note or task description",
        channel="Optional target channel (defaults to Direct Message if not set)",
        category="Category context for organizing your reminders",
    )
    @app_commands.choices(
        category=[app_commands.Choice(name=c.title(), value=c) for c in REMINDER_CATEGORIES],
    )
    async def remind_create(
        self,
        interaction: discord.Interaction,
        time: str,
        message: str,
        channel: Optional[discord.TextChannel] = None,
        category: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        cat_val = category.value if category else "general"
        ok, msg, reminder_id = await self.create_for(
            interaction.user, interaction.guild, channel, time, message, cat_val
        )
        if not ok or reminder_id is None:
            await interaction.followup.send(f"**[ERROR]** {msg}", ephemeral=True)
            return

        rec = await db.get_reminder(reminder_id)
        ends_at = rec["ends_at"] if rec else datetime.now(timezone.utc)
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)
        clean_message = rec["message"] if rec else message.strip()
        user_tz_name = await db.get_user_timezone(interaction.user.id)
        ts = int(ends_at.timestamp())
        target_str = channel.mention if channel else "Direct Message (DM)"

        fields = [
            ("Due", f"<t:{ts}:F> (<t:{ts}:R>)", False),
            ("Target", target_str, True),
            ("Category", f"`[{cat_val.upper()}]`", True),
            ("Timezone Used", f"`{user_tz_name}`", True),
        ]
        view = create_v2_card_view(
            title=f"Reminder Created (#{reminder_id})",
            description=f"**Message**: {clean_message}",
            fields=fields,
            footer="Manage all reminders with /remind list",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)

    @remind_group.command(name="list", description="Open your interactive reminder dashboard")
    @command_cooldown(1, 3.0)
    async def remind_list(self, interaction: discord.Interaction) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        user_tz = await db.get_user_timezone(interaction.user.id)
        view = ReminderListView(
            bot=self.bot,
            user_id=interaction.user.id,
            user_name=str(interaction.user),
            user_tz=user_tz,
            status_filter="active",
            page=0,
        )
        await view.load_data()
        await interaction.followup.send(view=view)

    @remind_group.command(name="cancel", description="Directly cancel an active reminder by its ID")
    @command_cooldown(1, 3.0)
    @app_commands.describe(reminder="Select the active reminder to cancel")
    @app_commands.autocomplete(reminder=active_reminder_autocomplete)
    async def remind_cancel(self, interaction: discord.Interaction, reminder: int) -> None:
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        success, msg = await self.cancel_for(interaction.user.id, reminder)
        if success:
            view = create_v2_card_view(
                title="Reminder Canceled",
                description=f"**[CANCELED]** Reminder `#{reminder}` has been canceled.\nIt will not trigger.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=view)
        else:
            await interaction.followup.send(f"**[ERROR]** {msg}", ephemeral=True)

    # --- BACKGROUND LOOP: CHECK DUE REMINDERS ---
    @tasks.loop(seconds=10)
    async def reminder_check_loop(self) -> None:
        """Background worker that executes due reminders with a robust fallback delivery pipeline."""
        db: DatabaseManager = getattr(self.bot, "db_manager", None)
        if not db:
            return

        try:
            now_utc = datetime.now(timezone.utc)
            due_reminders = await db.get_active_reminders_due(now_utc)

            for r in due_reminders:
                try:
                    r_id = r["reminder_id"]
                    user_id = r["user_id"]
                    channel_id = r.get("channel_id")
                    message_text = r["message"]
                    category = r.get("category") or "general"
                    ends_at = r["ends_at"]
                    if ends_at.tzinfo is None:
                        ends_at = ends_at.replace(tzinfo=timezone.utc)
                    original_ts = int(ends_at.timestamp())

                    # Fallback Delivery Pipeline
                    # Always deliver to user inbox
                    try:
                        await db.add_inbox_message(
                            user_id=user_id,
                            title=f"Reminder: {category.title()}",
                            content=f"**Message**: {message_text}\n*Originally scheduled for <t:{original_ts}:F>*",
                        )
                    except Exception as inbox_err:
                        logger.error(f"Failed to record reminder #{r_id} in inbox: {inbox_err}")

                    # Step A: Target Channel delivery (if configured)
                    if channel_id:
                        try:
                            target_channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)
                            if isinstance(target_channel, discord.abc.Messageable):
                                ch_guild = getattr(target_channel, "guild", None)
                                ch_guild_id = ch_guild.id if ch_guild else None
                                if ch_guild is not None:
                                    # Access is checked again now: the member may have left, been banned or lost access.
                                    from utils.members import resolve_member

                                    owner = await resolve_member(ch_guild, user_id)
                                    owner_perms = target_channel.permissions_for(owner) if owner else None
                                    if not owner_perms or not (owner_perms.view_channel and owner_perms.send_messages):
                                        raise PermissionError("member can no longer post in that channel")
                                if ch_guild_id:
                                    try:
                                        from utils.censor import resolve_censor_mode
                                        await resolve_censor_mode(self.bot, ch_guild_id)
                                    except Exception:
                                        pass
                                alert_view = ReminderAlertView(
                                    bot=self.bot,
                                    reminder_id=r_id,
                                    user_id=user_id,
                                    category=category,
                                    message_text=message_text,
                                    original_ts=original_ts,
                                    guild_id=ch_guild_id,
                                )
                                await target_channel.send(view=alert_view)
                                await target_channel.send(
                                    f"<@{user_id}>",
                                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=user_id)]),
                                )
                        except Exception as ch_err:
                            logger.debug(f"Channel delivery failed for reminder #{r_id} in channel {channel_id}: {ch_err}")

                    # Step B: Direct Message delivery
                    try:
                        target_user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                        if target_user:
                            dm_view = ReminderAlertView(
                                bot=self.bot,
                                reminder_id=r_id,
                                user_id=user_id,
                                category=category,
                                message_text=message_text,
                                original_ts=original_ts,
                            )
                            await target_user.send(view=dm_view)
                    except Exception as dm_err:
                        logger.debug(f"DM delivery failed for reminder #{r_id} to user {user_id}: {dm_err}")

                    # State Update: Mark reminder as completed
                    await db.update_reminder_status(r_id, "completed")
                    logger.info(f"Reminder #{r_id} marked completed.")
                except Exception as r_err:
                    logger.error(f"Error processing due reminder #{r.get('reminder_id', 'unknown')}: {r_err}", exc_info=True)

        except Exception as e:
            logger.error(f"Error in reminder_check_loop: {e}", exc_info=True)

    @reminder_check_loop.before_loop
    async def before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Reminders(bot))
