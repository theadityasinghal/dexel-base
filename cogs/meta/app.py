import os
import sys
import time
import discord
from discord import app_commands
from discord.ext import commands
from config import config
from utils.rate_limiter import command_cooldown, GlobalRateLimiter
from utils.ui import (
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    create_card,
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_view,
    create_v2_card_container,
)


async def build_about_embed(bot: commands.Bot) -> discord.Embed:
    """Construct the modern telemetry card with live bot metrics."""
    bot_user = bot.user
    bot_name = bot_user.name if bot_user else "Dexel"
    avatar_url = bot_user.display_avatar.url if bot_user else None

    # Latency & status
    latency_ms = round(bot.latency * 1000)
    if latency_ms < 100:
        ping_status = "Excellent"
    elif latency_ms < 200:
        ping_status = "Good"
    else:
        ping_status = "High"

    start_time = getattr(bot, "start_time", discord.utils.utcnow())
    start_timestamp = int(start_time.timestamp())

    # Database connection pool latency check
    db_pool = getattr(bot, "db_pool", None)
    if db_pool:
        start_db = time.perf_counter()
        try:
            async with db_pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            db_lat = round((time.perf_counter() - start_db) * 1000, 1)
            db_status = f"{db_lat}ms"
        except Exception:
            db_status = "Error"
    else:
        db_status = "Not Connected"

    total_users = sum(g.member_count or 0 for g in bot.guilds)

    fields = [
        (
            "System Telemetry",
            (
                f"{EMOJI_REPLYCONT} **Servers:** `{len(bot.guilds):,}`\n"
                f"{EMOJI_REPLYCONT} **Users:** `{total_users:,}`\n"
                f"{EMOJI_REPLY} **Owner:** <@{config.OWNER_ID}>"
            ),
            True,
        ),
        (
            "Performance",
            (
                f"{EMOJI_REPLYCONT} **Latency:** `{latency_ms}ms` ({ping_status})\n"
                f"{EMOJI_REPLYCONT} **Database:** `{db_status}`\n"
                f"{EMOJI_REPLY} **Uptime:** <t:{start_timestamp}:R>"
            ),
            True,
        ),
    ]

    return create_card(
        title=f"About {bot_name}",
        subtitle="A modern multi-purpose Discord assistant and server management engine.",
        fields=fields,
        thumbnail_url=avatar_url,
        footer=None,
        include_divider=True,
        color=COLOR_DEFAULT,
    )


class GuildInviteModal(discord.ui.Modal, title="Generate Server Invite"):
    """Modal allowing the bot owner to enter a server ID and retrieve/generate an invite link."""

    guild_id_input = discord.ui.TextInput(
        label="Guild ID",
        placeholder="Enter 17-19 digit Discord Server ID",
        required=True,
        min_length=15,
        max_length=22,
    )

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("This tool is restricted to the bot owner.", ephemeral=True)
            return

        raw_id = self.guild_id_input.value.strip()
        try:
            guild_id = int(raw_id)
        except ValueError:
            await interaction.response.send_message(f"Invalid Guild ID: `{raw_id}`. Please enter numeric digits.", ephemeral=True)
            return

        guild = self.bot.get_guild(guild_id)
        if not guild:
            await interaction.response.send_message(
                f"Bot is not currently in a server with ID `{guild_id}`.\n"
                f"Make sure Dexel has been added to that guild.",
                ephemeral=True,
            )
            return

        # Attempt to find or generate an invite
        invite_url = None

        # Check vanity first
        if "VANITY_URL" in guild.features:
            try:
                vanity = await guild.vanity_invite()
                if vanity and vanity.url:
                    invite_url = vanity.url
            except Exception:
                pass

        # Check existing invites
        if not invite_url and guild.me and guild.me.guild_permissions.manage_guild:
            try:
                invites = await guild.invites()
                if invites:
                    invite_url = invites[0].url
            except Exception:
                pass

        # Try creating a new invite
        if not invite_url and guild.me:
            for channel in guild.text_channels:
                if channel.permissions_for(guild.me).create_instant_invite:
                    try:
                        invite = await channel.create_invite(
                            max_age=86400,
                            max_uses=5,
                            reason=f"Owner requested invite via /about ({interaction.user})",
                        )
                        invite_url = invite.url
                        break
                    except Exception:
                        continue

        owner = guild.owner
        owner_name = f"{owner} (<@{guild.owner_id}>)" if owner else f"`{guild.owner_id}`"
        created_ts = int(guild.created_at.timestamp())

        fields = [
            ("Server ID", f"`{guild.id}`"),
            ("Owner", owner_name),
            ("Members", f"`{guild.member_count:,}`"),
            ("Created", f"<t:{created_ts}:R>"),
        ]

        if invite_url:
            fields.append(("Invite Link", f"[**Join {guild.name}**]({invite_url})\n`{invite_url}`"))
        else:
            fields.append(("Invite Link", "*Could not generate invite link. Bot lacks `Create Invite` permission on text channels.*"))

        view = create_v2_card_view(
            title=f"Server Invite: {guild.name}",
            fields=fields,
            thumbnail_url=guild.icon.url if guild.icon else None,
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)


class AddBlacklistModal(discord.ui.Modal, title="Add to Dexel Blacklist"):
    target_id_input = discord.ui.TextInput(
        label="Target ID (User or Server ID)",
        placeholder="Enter 17-19 digit Discord ID",
        required=True,
        min_length=15,
        max_length=22,
    )
    target_type_input = discord.ui.TextInput(
        label="Target Type ('user' or 'guild')",
        placeholder="Type 'user' or 'guild'",
        required=True,
        min_length=4,
        max_length=5,
    )
    reason_input = discord.ui.TextInput(
        label="Reason for Blacklisting",
        placeholder="e.g. Exploiting API / Malicious usage",
        required=False,
        max_length=300,
    )

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Restricted to bot owner.", ephemeral=True)
            return

        raw_id = self.target_id_input.value.strip()
        try:
            target_id = int(raw_id)
        except ValueError:
            await interaction.response.send_message(f"Invalid numeric ID: `{raw_id}`.", ephemeral=True)
            return

        target_type = self.target_type_input.value.strip().lower()
        if target_type not in ["user", "guild"]:
            await interaction.response.send_message("Target type must be exactly `user` or `guild`.", ephemeral=True)
            return

        reason = self.reason_input.value.strip() or "No reason provided by owner."
        db = getattr(self.bot, "db_manager", None)
        if db:
            await db.add_blacklist(target_id, target_type, reason=reason, created_by=interaction.user.id)

        limiter = getattr(self.bot, "rate_limiter", None)
        if limiter:
            if target_type == "user":
                limiter.blacklisted_users[target_id] = reason
            else:
                limiter.blacklisted_guilds[target_id] = reason

        view = create_v2_card_view(
            title="🛡️ Target Added to Blacklist",
            description=f"Successfully blacklisted **{target_type.upper()}** `{target_id}`.\n\n**Reason:** {reason}",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)


class RemoveBlacklistModal(discord.ui.Modal, title="Remove from Dexel Blacklist"):
    target_id_input = discord.ui.TextInput(
        label="Target ID to Unban",
        placeholder="Enter 17-19 digit Discord ID",
        required=True,
        min_length=15,
        max_length=22,
    )
    target_type_input = discord.ui.TextInput(
        label="Target Type ('user' or 'guild')",
        placeholder="Type 'user' or 'guild'",
        required=True,
        min_length=4,
        max_length=5,
    )

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Restricted to bot owner.", ephemeral=True)
            return

        raw_id = self.target_id_input.value.strip()
        try:
            target_id = int(raw_id)
        except ValueError:
            await interaction.response.send_message(f"Invalid numeric ID: `{raw_id}`.", ephemeral=True)
            return

        target_type = self.target_type_input.value.strip().lower()
        if target_type not in ["user", "guild"]:
            await interaction.response.send_message("Target type must be exactly `user` or `guild`.", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        removed = False
        if db:
            removed = await db.remove_blacklist(target_id, target_type)

        limiter = getattr(self.bot, "rate_limiter", None)
        if limiter:
            if target_type == "user":
                limiter.blacklisted_users.pop(target_id, None)
            else:
                limiter.blacklisted_guilds.pop(target_id, None)

        if removed:
            view = create_v2_card_view(
                title="✅ Target Removed from Blacklist",
                description=f"Successfully removed **{target_type.upper()}** `{target_id}` from the blacklist.",
                accent_color=COLOR_DEFAULT,
            )
        else:
            view = create_v2_card_view(
                title="⚠️ Target Not Found",
                description=f"No active blacklist entry found for {target_type} `{target_id}`.",
                accent_color=COLOR_DEFAULT,
            )
        await interaction.response.send_message(view=view, ephemeral=True)


class OwnerDMModal(discord.ui.Modal, title="Send Direct Message to User"):
    """Modal allowing the bot owner to send a Components V2 DM directly to any user."""

    target_user_input = discord.ui.TextInput(
        label="Target User ID or Mention",
        placeholder="e.g. 123456789012345678",
        required=True,
        min_length=15,
        max_length=30,
    )
    title_input = discord.ui.TextInput(
        label="DM Title (Optional)",
        placeholder="e.g. Official Notice from Bot Owner",
        required=False,
        max_length=100,
    )
    message_input = discord.ui.TextInput(
        label="Message Description",
        placeholder="Type your message to the user here...",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=3000,
    )

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("This tool is restricted to the bot owner.", ephemeral=True)
            return

        raw_id = self.target_user_input.value.strip().replace("<@", "").replace(">", "").replace("!", "")
        try:
            target_id = int(raw_id)
        except ValueError:
            view = create_v2_card_view(
                title="⚠️ Invalid User ID",
                description=f"Could not parse `{raw_id}` as a valid numeric Discord User ID.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        target_user = self.bot.get_user(target_id)
        if not target_user:
            try:
                target_user = await self.bot.fetch_user(target_id)
            except Exception:
                target_user = None

        if not target_user:
            view = create_v2_card_view(
                title="⚠️ User Not Found",
                description=f"Discord could not locate any user with ID `{target_id}`.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        msg_title = self.title_input.value.strip() or "Message from Bot Owner"
        msg_content = self.message_input.value.strip()

        dm_view = create_v2_card_view(
            title=f"📩 {msg_title}",
            subtitle="Official Direct Communication from Dexel Management",
            description=msg_content,
            footer="Direct message dispatched by Dexel bot owner.",
            accent_color=COLOR_DEFAULT,
        )

        try:
            await target_user.send(view=dm_view, allowed_mentions=discord.AllowedMentions.none())
            success_view = create_v2_card_view(
                title="✅ Direct Message Dispatched",
                subtitle=f"Sent to {target_user} (`{target_user.id}`)",
                description=(
                    f"{EMOJI_REPLYCONT} **Recipient:** {target_user.mention} (`{target_user.id}`)\n"
                    f"{EMOJI_REPLYCONT} **Title:** {msg_title}\n"
                    f"{EMOJI_REPLY} **Content Length:** `{len(msg_content)} chars`"
                ),
                footer="DM successfully delivered to user's direct messages.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=success_view, ephemeral=True)
        except discord.Forbidden:
            error_view = create_v2_card_view(
                title="❌ Delivery Failed (DMs Closed)",
                description=f"Cannot send direct messages to {target_user.mention}. The user has direct messages disabled or has blocked the bot.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=error_view, ephemeral=True)
        except Exception as e:
            error_view = create_v2_card_view(
                title="❌ Delivery Error",
                description=f"An unexpected error occurred while delivering DM: `{e}`",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.response.send_message(view=error_view, ephemeral=True)


class OwnerBlacklistView(ModernV2LayoutView):
    """Interactive Components V2 management view for bot blacklist."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(timeout=180.0)
        self.bot = bot
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)
        container.add_item(discord.ui.TextDisplay("### 🛡️ Dexel Blacklist Control Panel\n*Manage bot-wide access restrictions for users and servers.*"))
        container.add_item(discord.ui.Separator(visible=True))

        desc = (
            f"{EMOJI_REPLYCONT} Click **View Active Blacklists** to see current blocked targets.\n"
            f"{EMOJI_REPLYCONT} Click **Add Blacklist** to block a user or server ID.\n"
            f"{EMOJI_REPLY} Click **Remove Blacklist** to unblock a target ID."
        )
        container.add_item(discord.ui.TextDisplay(desc))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        btn_view = discord.ui.Button(label="View Blacklists", emoji="📋", style=discord.ButtonStyle.primary, custom_id="bl_view")
        btn_view.callback = self.view_blacklists_button
        row.add_item(btn_view)

        btn_add = discord.ui.Button(label="Add Blacklist", emoji="➕", style=discord.ButtonStyle.danger, custom_id="bl_add")
        btn_add.callback = self.add_button
        row.add_item(btn_add)

        btn_remove = discord.ui.Button(label="Remove Blacklist", emoji="➖", style=discord.ButtonStyle.secondary, custom_id="bl_remove")
        btn_remove.callback = self.remove_button
        row.add_item(btn_remove)

        container.add_item(row)
        self.add_item(container)

    async def view_blacklists_button(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Restricted to bot owner.", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        entries = await db.load_all_blacklists() if db else []

        users_list = []
        guilds_list = []

        for row in entries:
            t_id = int(row["target_id"])
            t_type = row["target_type"].lower()
            reason = row.get("reason", "No reason provided")
            created_ts = int(row["created_at"].timestamp()) if row.get("created_at") else int(time.time())

            short_reason = str(reason).replace("\n", " ")
            if len(short_reason) > 80:
                short_reason = short_reason[:77] + "..."
            line = f"• `{t_id}` (<t:{created_ts}:R>): {short_reason}"
            if t_type == "user":
                users_list.append(line)
            else:
                guilds_list.append(line)

        fields = [
            (f"Blacklisted Users ({len(users_list)})", "\n".join(users_list[:15]) if users_list else "*No users blacklisted.*"),
            (f"Blacklisted Guilds ({len(guilds_list)})", "\n".join(guilds_list[:15]) if guilds_list else "*No servers blacklisted.*"),
        ]

        view = create_v2_card_view(
            title="🛡️ Dexel Active Blacklists",
            fields=fields,
            footer=f"Total: {len(entries)} blocked target(s)",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def add_button(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Restricted to bot owner.", ephemeral=True)
            return
        await interaction.response.send_modal(AddBlacklistModal(self.bot))

    async def remove_button(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("Restricted to bot owner.", ephemeral=True)
            return
        await interaction.response.send_modal(RemoveBlacklistModal(self.bot))


class AboutLayoutView(discord.ui.LayoutView):
    """Components V2 LayoutView containing telemetry stats and action buttons inside the card."""

    def __init__(self, bot: commands.Bot, is_owner: bool = False, cooldown_seconds: float = 5.0) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.is_owner = is_owner
        self.cooldown_seconds = cooldown_seconds
        self._last_refreshed: dict[int, float] = {}
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        bot_name = self.bot.user.name if self.bot.user else "Dexel"
        header_text = f"### About {bot_name}\n*A modern multi-purpose Discord assistant and server management engine.*"

        avatar_url = self.bot.user.display_avatar.url if (self.bot and self.bot.user and self.bot.user.display_avatar) else None
        if avatar_url and hasattr(discord.ui, "Section") and hasattr(discord.ui, "Thumbnail"):
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(avatar_url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Live Metrics
        latency_ms = round(self.bot.latency * 1000)
        ping_status = "Excellent" if latency_ms < 100 else ("Good" if latency_ms < 200 else "High")
        start_time = getattr(self.bot, "start_time", discord.utils.utcnow())
        start_timestamp = int(start_time.timestamp())

        db_pool = getattr(self.bot, "db_pool", None)
        db_status = "Connected" if db_pool else "Not Connected"

        total_users = sum(g.member_count or 0 for g in self.bot.guilds)

        telemetry_text = (
            f"**System Telemetry**\n"
            f"{EMOJI_REPLYCONT} **Servers:** `{len(self.bot.guilds):,}`\n"
            f"{EMOJI_REPLYCONT} **Users:** `{total_users:,}`\n"
            f"{EMOJI_REPLY} **Owner:** <@{config.OWNER_ID}>\n\n"
            f"**Performance**\n"
            f"{EMOJI_REPLYCONT} **Latency:** `{latency_ms}ms` ({ping_status})\n"
            f"{EMOJI_REPLYCONT} **Database:** `{db_status}`\n"
            f"{EMOJI_REPLY} **Uptime:** <t:{start_timestamp}:R>"
        )
        container.add_item(discord.ui.TextDisplay(telemetry_text))

        if self.is_owner:
            container.add_item(discord.ui.Separator(visible=True))
            owner_text = (
                f"**🔒 Owner Controls**\n"
                f"{EMOJI_REPLYCONT} **Generate Invite:** Create an instant invite link for any server Dexel is currently in.\n"
                f"{EMOJI_REPLYCONT} **Blacklist:** Security panel to view, add, or remove bot-wide bans for users or servers.\n"
                f"{EMOJI_REPLY} **Send DM:** Direct messenger to dispatch custom notices to any Discord user."
            )
            container.add_item(discord.ui.TextDisplay(owner_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Row 1: External Links
        row1 = discord.ui.ActionRow()
        if config.GUILD_INVITE_LINK:
            row1.add_item(discord.ui.Button(label="Support Server", url=config.GUILD_INVITE_LINK, style=discord.ButtonStyle.link))

        if len(row1.children) > 0:
            container.add_item(row1)

        # Row 2: Public Actions
        row2 = discord.ui.ActionRow()
        invite_url = config.INVITE_URL
        if not invite_url and self.bot.user:
            invite_url = discord.utils.oauth_url(
                self.bot.user.id,
                permissions=discord.Permissions(administrator=True),
                scopes=("bot", "applications.commands"),
            )
        if invite_url:
            row2.add_item(discord.ui.Button(label="Add to Server", url=invite_url, style=discord.ButtonStyle.link))

        refresh_btn = discord.ui.Button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="about_refresh")
        refresh_btn.callback = self._on_refresh_click
        row2.add_item(refresh_btn)

        container.add_item(row2)

        # Row 3: Owner Actions (Only for owner)
        if self.is_owner:
            owner_row = discord.ui.ActionRow()
            owner_invite_btn = discord.ui.Button(label="Generate Invite", style=discord.ButtonStyle.danger, custom_id="about_owner_invite")
            owner_invite_btn.callback = self._on_owner_invite_click
            owner_row.add_item(owner_invite_btn)

            owner_blacklist_btn = discord.ui.Button(label="Blacklist", emoji="🛡️", style=discord.ButtonStyle.secondary, custom_id="about_owner_blacklist")
            owner_blacklist_btn.callback = self._on_owner_blacklist_click
            owner_row.add_item(owner_blacklist_btn)

            owner_dm_btn = discord.ui.Button(label="Send DM", emoji="✉️", style=discord.ButtonStyle.secondary, custom_id="about_owner_dm")
            owner_dm_btn.callback = self._on_owner_dm_click
            owner_row.add_item(owner_dm_btn)

            container.add_item(owner_row)

        self.add_item(container)

    async def _on_refresh_click(self, interaction: discord.Interaction) -> None:
        now = time.time()
        last_time = self._last_refreshed.get(interaction.user.id, 0.0)
        remaining = self.cooldown_seconds - (now - last_time)

        if remaining > 0:
            await interaction.response.send_message(
                f"Please wait {round(remaining, 1)} seconds before refreshing again.",
                ephemeral=True,
            )
            return

        self._last_refreshed[interaction.user.id] = now
        self._build_layout()
        await interaction.response.edit_message(view=self)

    async def _on_owner_invite_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("This control is restricted to the bot owner.", ephemeral=True)
            return
        await interaction.response.send_modal(GuildInviteModal(self.bot))

    async def _on_owner_blacklist_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("This control is restricted to the bot owner.", ephemeral=True)
            return
        view = OwnerBlacklistView(self.bot)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _on_owner_dm_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != config.OWNER_ID:
            await interaction.response.send_message("This control is restricted to the bot owner.", ephemeral=True)
            return
        await interaction.response.send_modal(OwnerDMModal(self.bot))


class InviteLayoutView(discord.ui.LayoutView):
    """Components V2 LayoutView containing direct links to add Dexel and join support."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        container.add_item(discord.ui.TextDisplay("### 🌐 Dexel Invite Hub\n*Add Dexel to your Discord server.*"))
        container.add_item(discord.ui.Separator(visible=True))

        invite_url = config.INVITE_URL
        if not invite_url and self.bot.user:
            invite_url = discord.utils.oauth_url(
                self.bot.user.id,
                permissions=discord.Permissions(administrator=True),
                scopes=("bot", "applications.commands"),
            )

        desc_lines = []
        if invite_url:
            desc_lines.append(f"{EMOJI_REPLYCONT} **[Add Dexel to Your Server]({invite_url})**")
        if config.GUILD_INVITE_LINK:
            desc_lines.append(f"{EMOJI_REPLY} **[Join Support Server]({config.GUILD_INVITE_LINK})**")
        if desc_lines:
            desc_lines[-1] = desc_lines[-1].replace(EMOJI_REPLYCONT, EMOJI_REPLY)
            container.add_item(discord.ui.TextDisplay("\n".join(desc_lines)))
            container.add_item(discord.ui.Separator(visible=True))

        row1 = discord.ui.ActionRow()
        if invite_url:
            row1.add_item(discord.ui.Button(label="Add to Server", url=invite_url, style=discord.ButtonStyle.link))
        if config.GUILD_INVITE_LINK:
            row1.add_item(discord.ui.Button(label="Support Server", url=config.GUILD_INVITE_LINK, style=discord.ButtonStyle.link))
        if len(row1.children) > 0:
            container.add_item(row1)

        container.add_item(discord.ui.TextDisplay("-# Dexel Hub • Built in the open, breaks in the open, fixed in the open."))
        self.add_item(container)


class App(commands.Cog):
    """Meta commands about the bot itself."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="about", description="About Dexel bot.")
    @command_cooldown(1, 3.0)
    async def about(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        is_owner = (interaction.user.id == config.OWNER_ID)
        view = AboutLayoutView(self.bot, is_owner=is_owner)
        await interaction.followup.send(view=view)

    @app_commands.command(name="invite", description="Get invite links to add Dexel to your server or join the support server.")
    @command_cooldown(1, 3.0)
    async def invite(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        view = InviteLayoutView(self.bot)
        await interaction.followup.send(view=view)

    @app_commands.command(name="ping", description="Check the bot's latency")
    @command_cooldown(1, 3.0)
    async def ping(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        latency_ms = round(self.bot.latency * 1000)
        status = "Excellent" if latency_ms < 100 else ("Good" if latency_ms < 200 else "High")
        view = create_v2_card_view(
            title="🏓 Pong",
            subtitle=f"Gateway Latency: **{latency_ms}ms** ({status})",
            description=(
                f"{EMOJI_REPLYCONT} **WebSocket Heartbeat:** `{latency_ms}ms`\n"
                f"{EMOJI_REPLY} **Status Rating:** `{status}`"
            ),
            footer="Dexel Gateway Telemetry",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:    await bot.add_cog(App(bot))

