from __future__ import annotations

import logging
from typing import List, Dict, Any, Optional, Callable
import discord
from discord.ext import commands

from utils.modules.panel import SetupPanel, _get_db, send_result, settings_grid
from utils.permissions import check as perm_check
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernModal,
    ModernV2LayoutView,
    icon_button,
    module_header,
    nav_row,
)

logger = logging.getLogger("dexel.afk_ui")

DEFAULT_NOTICE_TITLE = "{user} is currently AFK"


# =============================================================================
# 1. MODAL: NOTICE TITLE
# =============================================================================
class AFKTitleModal(ModernModal, title="AFK notice title"):
    """Title of the notice people see when they mention you while you're AFK."""

    def __init__(self, panel: "AFKSetupPanel"):
        super().__init__()
        self.panel = panel
        self.value = discord.ui.TextInput(
            label="Title ({user} becomes your name)", placeholder=DEFAULT_NOTICE_TITLE, max_length=100,
            required=False, default=panel.user_cfg.get("embed_title") or None,
        )
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = self.value.value.strip() or None
        await self.panel.save_personal(interaction, "Notice title saved." if title else "Notice title is back to the default.",
                                       embed_title=title)


# =============================================================================
# 2. PANEL: /afk setup
# =============================================================================
class AFKSetupPanel(SetupPanel):
    """`/afk setup`: server switch for admins (configGate "user"), and "Your settings" for everyone.

    Personal settings live in user_settings (afk_* columns) (one row per user, every server). The panel also opens in
    DMs and in servers without Dexel, where only Your settings exist.
    """

    module = "afk"
    command_module = "user"
    title = "AFK"
    about = (
        "Use `/afk` with a reason to go AFK, in this server or everywhere.",
        "When someone mentions you, Dexel tells them you're away.",
        "Send a message and your AFK clears. Dexel can DM you the mentions you missed.",
        "`/afk list` shows who is AFK in this server.",
    )

    def __init__(self, bot: Any, author: Any, guild: Optional[discord.Guild], cfg: Dict[str, Any],
                 user_cfg: Dict[str, Any], is_admin: bool = False):
        self.user_cfg = dict(user_cfg)
        self.is_admin = bool(guild) and is_admin
        super().__init__(bot, author.id, guild, cfg)

    @staticmethod
    async def _load(bot: Any, user_id: int, guild: Optional[discord.Guild]):
        db = _get_db(bot)
        cfg = await db.get_module_config("afk", guild.id) if guild else {}
        return cfg, await db.get_afk_user_config(user_id)

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any, page: str = "home") -> "AFKSetupPanel":
        guild = bot.get_guild(interaction.guild_id) if interaction.guild_id else None
        member = interaction.user
        is_admin = bool(guild) and hasattr(member, "guild_permissions") and \
            perm_check(member, "user", "components", "afk_server")[0]
        cfg, user_cfg = await cls._load(bot, member.id, guild)
        panel = cls(bot, member, guild, cfg, user_cfg, is_admin)
        if page != "home":
            panel.page, panel._stack = page, ["home"]
            panel.render()
        await interaction.response.send_message(view=panel)
        try:
            panel.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        return panel

    async def reload(self) -> None:
        self.cfg, self.user_cfg = await self._load(self.bot, self.author_id, self.guild)

    @property
    def ready(self) -> bool:
        return True

    # --- pages ---
    def status(self) -> str:
        if not self.guild:
            return "**Your AFK settings apply in every server.**"
        on = bool(self.cfg.get("enabled"))
        if self.is_admin:
            if on:
                return "**AFK is on.** Mentions of AFK members get a notice, and AFK clears when they talk."
            return "**AFK is off.** Turn it on so AFK works for everyone in this server."
        if on:
            return "**AFK is on in this server.** Use `/afk` to go AFK."
        return "**AFK is off in this server.** Ask an admin to turn it on with `/afk setup`."

    def home_buttons(self) -> List[Any]:
        return [
            self.page_button("Your settings", "user", "personal", discord.ButtonStyle.primary),
            self.gate_button() if self.is_admin else None,
        ]

    def page_personal(self) -> List[Any]:
        c = self.user_cfg
        nick_on, dm_on = c.get("nick_change", True), c.get("notify_on_clear", True)
        return [
            self.header("**These settings are yours.** They apply in every server.", page="Your settings"),
            *settings_grid([
                ("Notice title", c.get("embed_title") or f"{DEFAULT_NOTICE_TITLE} (default)",
                 icon_button("Edit", "edit", callback=self._on_edit_title)),
                ("Add [AFK] to your nickname", "On" if nick_on else "Off",
                 icon_button("Turn off" if nick_on else "Turn on", "power", callback=self._on_toggle_nick)),
                ("DM you the mentions you missed", "On" if dm_on else "Off",
                 icon_button("Turn off" if dm_on else "Turn on", "power", callback=self._on_toggle_dm)),
            ]),
            discord.ui.Separator(visible=True),
            self.nav_row(),
        ]

    def page_settings(self) -> List[Any]:
        return self.page_personal()

    # --- personal writes (user_settings.afk_*, not a server row) ---
    async def save_personal(self, interaction: discord.Interaction, text: str, **values: Any) -> None:
        db = self.db
        if db is None:
            await send_result(interaction, "The database is unavailable right now. Try again in a moment.", ok=False)
            return
        await db.update_afk_user_config(self.author_id, **values)
        await self.done(interaction, text)

    async def _on_edit_title(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AFKTitleModal(self))

    async def _on_toggle_nick(self, interaction: discord.Interaction) -> None:
        on = not self.user_cfg.get("nick_change", True)
        await self.save_personal(interaction, f"[AFK] in your nickname is {'on' if on else 'off'}.", nick_change=on)

    async def _on_toggle_dm(self, interaction: discord.Interaction) -> None:
        on = not self.user_cfg.get("notify_on_clear", True)
        await self.save_personal(interaction, f"Missed mention DMs are {'on' if on else 'off'}.", notify_on_clear=on)


# =============================================================================
# 3. VIEW: CLEAR SELECT VIEW (MULTI-SERVER / DMS)
# =============================================================================
class AFKClearSelectView(ModernV2LayoutView):
    """View with a select dropdown to clear AFK status from specific servers or all."""

    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        afk_entries: List[Dict[str, Any]],
        on_clear_callback: Callable[[discord.Interaction, Optional[int], bool], Any],
    ):
        super().__init__(timeout=120)
        self.bot = bot
        self.user_id = user_id
        self.afk_entries = afk_entries
        self._on_clear_callback = on_clear_callback
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(module_header(
            "Clear AFK Status", "afk",
            "You are AFK in more than one place. Pick which one to clear."))
        container.add_item(discord.ui.Separator(visible=True))

        options: List[discord.SelectOption] = [
            discord.SelectOption(
                label="Clear All AFK Sessions",
                value="all",
                description="Remove AFK across all servers and global scope",
                emoji="🌐",
            )
        ]

        for entry in self.afk_entries:
            guild_id = entry.get("guild_id", 0)
            reason = (entry.get("reason") or "AFK")[:40]
            if entry.get("is_global") or guild_id == 0:
                options.append(
                    discord.SelectOption(
                        label="Global AFK",
                        value="0",
                        description=f"Reason: {reason}",
                        emoji="🌍",
                    )
                )
            else:
                guild = self.bot.get_guild(guild_id)
                guild_name = guild.name[:45] if guild else f"Server ({guild_id})"
                options.append(
                    discord.SelectOption(
                        label=guild_name,
                        value=str(guild_id),
                        description=f"Reason: {reason}",
                        emoji="📍",
                    )
                )

        select = discord.ui.Select(
            placeholder="Choose session to clear...",
            options=options[:25],
            min_values=1,
            max_values=1,
        )
        select.callback = self._on_select
        row = discord.ui.ActionRow(select)
        container.add_item(row)

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the command caller can use this selection.", ephemeral=True)
            return False
        return True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        select = interaction.data.get("values", [None])[0]
        if not select:
            return

        if select == "all":
            await self._on_clear_callback(interaction, None, True)
        else:
            guild_id = int(select)
            await self._on_clear_callback(interaction, guild_id, False)


# =============================================================================
# 4. VIEW: AFK LIST VIEW (PAGINATED SERVER LIST)
# =============================================================================
class AFKListView(ModernV2LayoutView):
    """Paginated list of server members currently marked as AFK."""

    ITEMS_PER_PAGE = 5

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        entries: List[Dict[str, Any]],
        author_id: int,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.entries = entries
        self.author_id = author_id
        self.page = 0
        self.total_pages = max(1, (len(entries) + self.ITEMS_PER_PAGE - 1) // self.ITEMS_PER_PAGE)
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        count = len(self.entries)
        status = (f"**{count} member{'s' if count != 1 else ''} AFK** in {self.guild.name[:80]}."
                  if count else f"**Nobody is AFK** in {self.guild.name[:80]} right now.")
        container.add_item(module_header("Active AFK Members", "afk", status))

        if not self.entries:
            container.add_item(discord.ui.Separator(visible=True))
            self.add_item(container)
            return

        start_idx = self.page * self.ITEMS_PER_PAGE
        page_entries = self.entries[start_idx : start_idx + self.ITEMS_PER_PAGE]

        lines = []
        for i, entry in enumerate(page_entries):
            user_id = entry["user_id"]
            user_display = f"<@{user_id}>"
            reason = entry.get("reason") or "Away from keyboard"
            since_dt = entry.get("since")
            since_ts = int(since_dt.timestamp()) if since_dt else 0

            scope_str = "Global" if entry.get("is_global") else "Server-Only"
            expires_at = entry.get("expires_at")
            expires_str = f" • Expires <t:{int(expires_at.timestamp())}:R>" if expires_at else ""

            prefix = EMOJI_REPLY if i == len(page_entries) - 1 else EMOJI_REPLYCONT
            lines.append(
                f"{prefix} **{user_display}** (`{scope_str}`)\n"
                f"  Reason: *\"{reason}\"*\n"
                f"  Away since: <t:{since_ts}:R>{expires_str}"
            )

        container.add_item(discord.ui.TextDisplay("\n\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        # Action row with pagination controls
        if self.total_pages > 1:
            row = discord.ui.ActionRow()

            row.add_item(icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev,
                                     disabled=(self.page == 0)))
            row.add_item(icon_button(f"Page {self.page + 1}/{self.total_pages} ({len(self.entries)} total)",
                                     "list", discord.ButtonStyle.secondary, disabled=True))
            row.add_item(icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next,
                                     disabled=(self.page >= self.total_pages - 1)))

            container.add_item(row)
            container.add_item(discord.ui.Separator(visible=True))

        container.add_item(discord.ui.TextDisplay("-# Mentions to AFK members automatically notify the sender."))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the command caller can navigate this page.", ephemeral=True)
            return False
        return True

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            self.page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.page < self.total_pages - 1:
            self.page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()


# =============================================================================
# 5. VIEW: AFK INBOX VIEW (PAGINATED DM PINGS)
# =============================================================================
class AFKInboxView(ModernV2LayoutView):
    """Paginated Components V2 view for delivering missed mentions to user DMs."""

    ITEMS_PER_PAGE = 5

    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        mentions: List[Dict[str, Any]],
        duration_away_str: str = "",
    ):
        super().__init__(timeout=86400)
        self.bot = bot
        self.user_id = user_id
        self.mentions = mentions
        self.duration_away_str = duration_away_str
        self.page = 0
        self.total_pages = max(1, (len(mentions) + self.ITEMS_PER_PAGE - 1) // self.ITEMS_PER_PAGE)
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        header_text = (
            f"Your AFK status was cleared"
            f"{f' after **{self.duration_away_str}**' if self.duration_away_str else ''}.\n"
            f"Here are the pings you received while you were away:"
        )
        container.add_item(module_header("Welcome Back", "afk", header_text))
        container.add_item(discord.ui.Separator(visible=True))

        if not self.mentions:
            container.add_item(discord.ui.TextDisplay("You received no mentions while you were AFK."))
            container.add_item(discord.ui.Separator(visible=True))
            self.add_item(container)
            return

        start_idx = self.page * self.ITEMS_PER_PAGE
        page_mentions = self.mentions[start_idx : start_idx + self.ITEMS_PER_PAGE]

        lines = []
        for i, ping in enumerate(page_mentions):
            author_name = ping.get("author_name") or f"User ({ping.get('author_id')})"
            guild_id = ping.get("guild_id", 0)
            channel_id = ping.get("channel_id", 0)
            guild = self.bot.get_guild(guild_id)
            channel = self.bot.get_channel(channel_id)

            guild_str = guild.name if guild else f"Server ({guild_id})"
            channel_str = f"#{channel.name}" if hasattr(channel, "name") else f"Channel ({channel_id})"

            created_at = ping.get("created_at")
            ts_str = f"<t:{int(created_at.timestamp())}:R>" if created_at else ""
            jump_url = ping.get("jump_url") or ""
            snippet = ping.get("content_snippet") or "*(No snippet)*"

            prefix = EMOJI_REPLY if i == len(page_mentions) - 1 else EMOJI_REPLYCONT
            link_part = f" • [Jump to Message]({jump_url})" if jump_url else ""
            lines.append(
                f"{prefix} **{author_name}** in `{channel_str}` (`{guild_str}`) {ts_str}\n"
                f"  *\"{snippet}\"*{link_part}"
            )

        container.add_item(discord.ui.TextDisplay("\n\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True))

        if self.total_pages > 1:
            row = discord.ui.ActionRow()

            row.add_item(icon_button(None, "prev", discord.ButtonStyle.secondary, self._on_prev,
                                     disabled=(self.page == 0)))
            row.add_item(icon_button(f"Page {self.page + 1}/{self.total_pages} ({len(self.mentions)} total)",
                                     "list", discord.ButtonStyle.secondary, disabled=True))
            row.add_item(icon_button(None, "forward", discord.ButtonStyle.secondary, self._on_next,
                                     disabled=(self.page >= self.total_pages - 1)))

            container.add_item(row)
            container.add_item(discord.ui.Separator(visible=True))

        container.add_item(discord.ui.TextDisplay("-# You can adjust your notification settings anytime with `/afk setup`."))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the recipient of this inbox can navigate.", ephemeral=True)
            return False
        return True

    async def _on_prev(self, interaction: discord.Interaction) -> None:
        if self.page > 0:
            self.page -= 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()

    async def _on_next(self, interaction: discord.Interaction) -> None:
        if self.page < self.total_pages - 1:
            self.page += 1
            self._build_layout()
            await interaction.response.edit_message(view=self)
        else:
            await interaction.response.defer()


# =============================================================================
# EMPTY SETUP HOOK (Required for AGENTS.md Rule 2)
# =============================================================================
async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
