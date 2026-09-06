from __future__ import annotations

import logging
from typing import List, Dict, Any, Optional, Callable
import discord
from discord.ext import commands

from utils.ui import (
    COLOR_DEFAULT,
    COLOR_PREMIUM,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
)

logger = logging.getLogger("dexel.afk_ui")


# =============================================================================
# 1. MODAL: CUSTOM EMBED TITLE
# =============================================================================
class AFKCustomTitleModal(discord.ui.Modal, title="AFK Notification Title"):
    """Modal for customizing the title shown when someone pings an AFK user."""

    custom_title = discord.ui.TextInput(
        label="Custom Title ({user} will be replaced)",
        placeholder="e.g. {user} is currently away studying",
        max_length=100,
        required=False,
    )

    def __init__(self, current_title: Optional[str] = None, on_submit_callback: Optional[Callable] = None):
        super().__init__()
        if current_title:
            self.custom_title.default = current_title
        self._callback = on_submit_callback

    async def on_submit(self, interaction: discord.Interaction) -> None:
        val = self.custom_title.value.strip() if self.custom_title.value else None
        if self._callback:
            await self._callback(interaction, val)
        else:
            await interaction.response.defer()


# =============================================================================
# 2. VIEW: USER AFK CONFIG PANEL
# =============================================================================
class AFKConfigView(ModernV2LayoutView):
    """Modern Components V2 user settings panel for personal AFK behavior."""

    def __init__(
        self,
        bot: commands.Bot,
        user_id: int,
        config: Dict[str, Any],
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.user_id = user_id
        self.config = config
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        title = self.config.get("embed_title") or "*Default (`{user} is currently AFK`)*"
        nick_status = "ENABLED" if self.config.get("nick_change", True) else "DISABLED"
        notify_status = "ENABLED" if self.config.get("notify_on_clear", True) else "DISABLED"

        container.add_item(discord.ui.TextDisplay("## ⚙️ AFK Personal Preferences"))
        body = (
            "Customize how Dexel manages your AFK status across servers.\n\n"
            f"{EMOJI_REPLYCONT} **Custom Embed Title**: {title}\n"
            f"{EMOJI_REPLYCONT} **Auto-Nickname `[AFK]`**: `{nick_status}`\n"
            f"{EMOJI_REPLY} **DM Mentions Inbox on Return**: `{notify_status}`"
        )
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()

        title_btn = discord.ui.Button(
            label="Edit Title",
            emoji="✏️",
            style=discord.ButtonStyle.secondary,
        )
        title_btn.callback = self._on_edit_title
        row.add_item(title_btn)

        nick_btn = discord.ui.Button(
            label=f"Nickname: {'ON' if self.config.get('nick_change', True) else 'OFF'}",
            style=discord.ButtonStyle.success if self.config.get("nick_change", True) else discord.ButtonStyle.secondary,
        )
        nick_btn.callback = self._on_toggle_nick
        row.add_item(nick_btn)

        notify_btn = discord.ui.Button(
            label=f"DM Inbox: {'ON' if self.config.get('notify_on_clear', True) else 'OFF'}",
            style=discord.ButtonStyle.success if self.config.get("notify_on_clear", True) else discord.ButtonStyle.secondary,
        )
        notify_btn.callback = self._on_toggle_notify
        row.add_item(notify_btn)

        container.add_item(row)
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Changes are saved automatically and apply to all servers."))

        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the command caller can use this settings panel.", ephemeral=True)
            return False
        return True

    async def _on_edit_title(self, interaction: discord.Interaction) -> None:
        async def on_modal_submit(modal_inter: discord.Interaction, new_title: Optional[str]) -> None:
            db = getattr(self.bot, "db_manager", None)
            if db:
                await db.update_afk_user_config(self.user_id, embed_title=new_title)
                self.config["embed_title"] = new_title
            self._build_layout()
            await modal_inter.response.edit_message(view=self)

        modal = AFKCustomTitleModal(
            current_title=self.config.get("embed_title"),
            on_submit_callback=on_modal_submit,
        )
        await interaction.response.send_modal(modal)

    async def _on_toggle_nick(self, interaction: discord.Interaction) -> None:
        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        new_val = not self.config.get("nick_change", True)
        self.config["nick_change"] = new_val
        await db.update_afk_user_config(self.user_id, nick_change=new_val)
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def _on_toggle_notify(self, interaction: discord.Interaction) -> None:
        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        new_val = not self.config.get("notify_on_clear", True)
        self.config["notify_on_clear"] = new_val
        await db.update_afk_user_config(self.user_id, notify_on_clear=new_val)
        self._build_layout()
        await interaction.response.edit_message(view=self)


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

        container.add_item(discord.ui.TextDisplay("## 💤 Clear AFK Status"))
        container.add_item(discord.ui.TextDisplay("You have active AFK sessions in multiple locations. Select which one to clear:"))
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

        container.add_item(discord.ui.TextDisplay(f"## 💤 Active AFK Members — {self.guild.name}"))

        if not self.entries:
            container.add_item(discord.ui.TextDisplay("No members are currently marked as AFK in this server."))
            container.add_item(discord.ui.Separator(visible=True))
            self.add_item(container)
            return

        start_idx = self.page * self.ITEMS_PER_PAGE
        page_entries = self.entries[start_idx : start_idx + self.ITEMS_PER_PAGE]

        lines = []
        for i, entry in enumerate(page_entries):
            user_id = entry["user_id"]
            member = self.guild.get_member(user_id)
            user_display = member.mention if member else f"<@{user_id}>"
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

            prev_btn = discord.ui.Button(
                label="Previous",
                emoji="◀️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page == 0),
            )
            prev_btn.callback = self._on_prev
            row.add_item(prev_btn)

            indicator = discord.ui.Button(
                label=f"Page {self.page + 1}/{self.total_pages} ({len(self.entries)} total)",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
            row.add_item(indicator)

            next_btn = discord.ui.Button(
                label="Next",
                emoji="▶️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page >= self.total_pages - 1),
            )
            next_btn.callback = self._on_next
            row.add_item(next_btn)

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

        container.add_item(discord.ui.TextDisplay("## 📬 AFK Mention Inbox — Welcome Back!"))
        header_text = (
            f"Your AFK status was cleared"
            f"{f' after **{self.duration_away_str}**' if self.duration_away_str else ''}.\n"
            f"Here are the pings you received while you were away:"
        )
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        if not self.mentions:
            container.add_item(discord.ui.TextDisplay("✨ You received no mentions while you were AFK!"))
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

            prev_btn = discord.ui.Button(
                label="Previous",
                emoji="◀️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page == 0),
            )
            prev_btn.callback = self._on_prev
            row.add_item(prev_btn)

            indicator = discord.ui.Button(
                label=f"Page {self.page + 1}/{self.total_pages} ({len(self.mentions)} total)",
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
            row.add_item(indicator)

            next_btn = discord.ui.Button(
                label="Next",
                emoji="▶️",
                style=discord.ButtonStyle.secondary,
                disabled=(self.page >= self.total_pages - 1),
            )
            next_btn.callback = self._on_next
            row.add_item(next_btn)

            container.add_item(row)
            container.add_item(discord.ui.Separator(visible=True))

        container.add_item(discord.ui.TextDisplay("-# You can adjust your notification settings anytime with `/afkconfig`."))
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
