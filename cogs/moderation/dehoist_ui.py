import asyncio
from collections import Counter
from typing import Optional, Dict, Any, List, Tuple, Set
import discord
from discord.ext import commands

from config import config
from utils.dehoist_helper import (
    is_hoisted,
    cleanse_name,
    check_member_dehoistable,
    get_hoist_char,
)
from utils.autolog_dispatcher import AutoLogDispatcher, deduplicator
from utils.ui import (
    COLOR_DEFAULT,
    ModernV2LayoutView,
    create_v2_card_container,
    create_v2_card_view,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
)


# --- Generic Fallback Template Modal ---
class DehoistFallbackModal(discord.ui.Modal, title="Configure Fallback Nickname"):
    def __init__(self, parent_view: "DehoistDashboardView", current_val: str):
        super().__init__()
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label="Fallback Nickname Template",
            placeholder="e.g. Dehoisted {username} or Clean {username}",
            default=current_val,
            max_length=32,
            required=True,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction):
        new_val = self.input_field.value.strip()
        if not new_val:
            new_val = "Dehoisted {username}"

        self.parent_view.data["fallback_name"] = new_val
        db = await self.parent_view.get_db()
        if db:
            await db.update_dehoist_config(self.parent_view.guild.id, fallback_name=new_val)

        await self.parent_view.update_view(interaction)


# --- Custom Hoist Characters Modal ---
class DehoistCustomCharsModal(discord.ui.Modal, title="Configure Custom Hoist Characters"):
    def __init__(self, parent_view: "DehoistDashboardView", current_val: str):
        super().__init__()
        self.parent_view = parent_view
        self.input_field = discord.ui.TextInput(
            label="Extra Custom Characters",
            placeholder="e.g. ⚡👑💎 (Leave blank for standard symbols only)",
            default=current_val,
            max_length=100,
            required=False,
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction):
        new_val = self.input_field.value.strip()
        self.parent_view.data["custom_hoist_chars"] = new_val
        db = await self.parent_view.get_db()
        if db:
            await db.update_dehoist_config(self.parent_view.guild.id, custom_hoist_chars=new_val)

        await self.parent_view.update_view(interaction)


# --- Dehoist Single User Modal ---
class DehoistSingleUserModal(discord.ui.Modal, title="Dehoist Individual Member"):
    def __init__(self, parent_view: "DehoistDashboardView"):
        super().__init__()
        self.parent_view = parent_view
        self.user_input = discord.ui.TextInput(
            label="Member ID or Username/Tag",
            placeholder="e.g. 123456789012345678 or username",
            max_length=64,
            required=True,
        )
        self.nick_input = discord.ui.TextInput(
            label="Custom Clean Nickname (Optional)",
            placeholder="Leave empty to auto-cleanse using current strategy",
            max_length=32,
            required=False,
        )
        self.add_item(self.user_input)
        self.add_item(self.nick_input)

    async def on_submit(self, interaction: discord.Interaction):
        guild = self.parent_view.guild
        query = self.user_input.value.strip()
        custom_nick = self.nick_input.value.strip() or None

        member: Optional[discord.Member] = None
        if query.isdigit():
            member = guild.get_member(int(query))
        if not member:
            member = discord.utils.find(
                lambda m: m.name.lower() == query.lower() or m.display_name.lower() == query.lower(),
                guild.members,
            )

        if not member:
            container = create_v2_card_container(
                title="❌ Member Not Found",
                description=f"Could not find a member matching `{query}` in **{guild.name}**.\n\nPlease verify their User ID or username.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        bot_member = guild.me
        if not bot_member.guild_permissions.manage_nicknames:
            container = create_v2_card_container(
                title="❌ Permission Denied",
                description="Dexel does not have the **Manage Nicknames** permission in this server.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        old_name = member.display_name
        is_hoisted_val, auto_cleansed, skip_reason = check_member_dehoistable(
            member=member,
            bot_member=bot_member,
            config=self.parent_view.data,
            moderator=interaction.user if isinstance(interaction.user, discord.Member) else None,
        )

        if skip_reason:
            container = create_v2_card_container(
                title="⚠️ Cannot Dehoist Member",
                description=f"Cannot dehoist {member.mention} (`{member.id}`):\n\n{EMOJI_REPLY} **Reason**: {skip_reason}",
                accent_color=discord.Color.orange(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        target_name = custom_nick or auto_cleansed or cleanse_name(old_name, username=member.name)
        target_name = target_name[:32]

        try:
            deduplicator.mark_action(guild.id, member.id, "NICK_CHANGE")
            await member.edit(nick=target_name, reason=f"Dehoisted by {interaction.user} ({interaction.user.id})")
        except discord.Forbidden:
            container = create_v2_card_container(
                title="❌ Hierarchy / Permission Error",
                description=f"Discord rejected the nickname change for {member.mention}. Ensure Dexel's role is positioned above their top role.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return
        except Exception as err:
            container = create_v2_card_container(
                title="❌ Error Updating Nickname",
                description=f"An unexpected error occurred while dehoisting {member.mention}: `{err}`",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Record in mod_logs
        db = await self.parent_view.get_db()
        if db:
            try:
                await db.add_mod_log(
                    guild_id=guild.id,
                    target_id=member.id,
                    moderator_id=interaction.user.id,
                    action_type="DEHOIST",
                    reason=f"Manual dehoist: '{old_name}' -> '{target_name}'",
                )
            except Exception:
                pass

        # Dispatch AutoLog
        log_container = create_v2_card_container(
            title="🛡️ Member Dehoisted (Manual)",
            description=(
                f"**Target**: {member.mention} (`{member.id}`)\n"
                f"{EMOJI_REPLYCONT} **Old Name**: `{old_name}`\n"
                f"{EMOJI_REPLYCONT} **New Nickname**: `{target_name}`\n"
                f"{EMOJI_REPLY} **Moderator**: {interaction.user.mention} (`{interaction.user.id}`)"
            ),
            thumbnail_url=member.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        log_view = ModernV2LayoutView()
        log_view.add_item(log_container)
        await AutoLogDispatcher.dispatch(self.parent_view.bot, guild, "moderation", "automod", log_view)

        # Send response container
        res_container = create_v2_card_container(
            title="✅ Member Dehoisted Successfully",
            description=(
                f"Successfully cleansed nickname for {member.mention} (`{member.id}`).\n\n"
                f"{EMOJI_REPLYCONT} **Original Name**: `{old_name}`\n"
                f"{EMOJI_REPLYCONT} **Cleansed Nickname**: `{target_name}`\n"
                f"{EMOJI_REPLY} **Moderator**: {interaction.user.mention}"
            ),
            thumbnail_url=member.display_avatar.url,
            accent_color=COLOR_DEFAULT,
        )
        res_view = ModernV2LayoutView()
        res_view.add_item(res_container)
        await interaction.response.send_message(view=res_view, ephemeral=True)


# --- 1. Main Dehoist Dashboard View (Components V2 Only) ---
class DehoistDashboardView(ModernV2LayoutView):
    """
    Master Interactive Components V2 Control Center for Dexel Dehoist System.
    Strictly uses Discord Components V2 Containers (NO legacy embeds).
    """

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, data: Dict[str, Any]):
        super().__init__(timeout=300)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = dict(data)
        self.build_components()

    async def get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.db_pool)
        return db

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            msg_container = create_v2_card_container(
                title="🔒 Access Restricted",
                description="Only the administrator who opened this Dehoist Control Center can interact with its controls.",
                accent_color=discord.Color.red(),
            )
            view = ModernV2LayoutView()
            view.add_item(msg_container)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def update_view(self, interaction: discord.Interaction):
        db = await self.get_db()
        if db:
            self.data = await db.get_dehoist_config(self.guild.id)

        self.build_components()
        if interaction.response.is_done():
            await interaction.message.edit(view=self)
        else:
            await interaction.response.edit_message(view=self)

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header with Guild Icon
        header_text = f"### 🛡️ Dehoist Control Center — {self.guild.name}\n*Automated member list sanitization & anti-hoisting protection*"
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Educational Explanation of Dehoisting
        explanation_text = (
            "**What is Dehoisting?**\n"
            "Hoisting is when members prepend special characters (like `!`, `?`, `.`, `$`, symbols, zalgo, or invisible unicode) "
            "to their username or nickname to artificially force their name alphabetically to the very top of Discord member lists.\n\n"
            "Dexel's **Dehoist System** detects, cleanses, and standardizes these nicknames both in real-time (on join / nickname change) "
            "and on-demand via server-wide batch scans."
        )
        container.add_item(discord.ui.TextDisplay(explanation_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Configuration Overview
        is_auto = self.data.get("auto_dehoist_enabled", False)
        auto_status = "`🟢 Enabled (Active on Join & Name Update)`" if is_auto else "`🔴 Disabled`"
        strategy = self.data.get("action_mode", "strip").upper()
        strategy_desc = "Strip Leading Characters" if strategy == "STRIP" else "Replace with Fallback Name"
        fallback = self.data.get("fallback_name", "Dehoisted {username}")
        custom_chars = self.data.get("custom_hoist_chars", "")
        custom_chars_str = f"`{custom_chars}`" if custom_chars else "*None (Standard symbols & invisible unicode)*"
        ignore_bots = self.data.get("ignore_bots", True)
        ignore_bots_str = "`Enabled`" if ignore_bots else "`Disabled`"

        exempt_roles = self.data.get("exempt_roles", [])
        if exempt_roles:
            exempt_mentions = [f"<@&{r}>" for r in exempt_roles]
            exempt_roles_str = ", ".join(exempt_mentions)
        else:
            exempt_roles_str = "*None*"

        config_summary = (
            f"**Current Configuration**\n"
            f"{EMOJI_REPLYCONT} **Auto-Dehoist**: {auto_status}\n"
            f"{EMOJI_REPLYCONT} **Cleansing Strategy**: `{strategy}` ({strategy_desc})\n"
            f"{EMOJI_REPLYCONT} **Fallback Template**: `{fallback}`\n"
            f"{EMOJI_REPLYCONT} **Custom Hoist Chars**: {custom_chars_str}\n"
            f"{EMOJI_REPLYCONT} **Ignore Bots**: {ignore_bots_str}\n"
            f"{EMOJI_REPLY} **Exempt Roles**: {exempt_roles_str}"
        )
        container.add_item(discord.ui.TextDisplay(config_summary))
        container.add_item(discord.ui.Separator(visible=True))

        # Row 0: Quick Action Operations (Scan, Batch Dehoist, Single User)
        row_actions = discord.ui.ActionRow()

        btn_scan = discord.ui.Button(label="Scan Server", style=discord.ButtonStyle.primary, emoji="🔍")
        btn_scan.callback = self._on_scan_clicked
        row_actions.add_item(btn_scan)

        btn_batch = discord.ui.Button(label="Dehoist All (Batch)", style=discord.ButtonStyle.danger, emoji="🧹")
        btn_batch.callback = self._on_batch_clicked
        row_actions.add_item(btn_batch)

        btn_single = discord.ui.Button(label="Dehoist User", style=discord.ButtonStyle.secondary, emoji="👤")
        btn_single.callback = self._on_single_user_clicked
        row_actions.add_item(btn_single)

        container.add_item(row_actions)

        # Row 1: Primary Toggles (Auto-Dehoist, Strategy Mode, Ignore Bots)
        row_toggles = discord.ui.ActionRow()

        btn_auto = discord.ui.Button(
            label="Auto-Dehoist: ON" if is_auto else "Auto-Dehoist: OFF",
            style=discord.ButtonStyle.success if is_auto else discord.ButtonStyle.secondary,
            emoji="⚡",
        )
        btn_auto.callback = self._toggle_auto_dehoist
        row_toggles.add_item(btn_auto)

        btn_strategy = discord.ui.Button(
            label=f"Mode: {strategy}",
            style=discord.ButtonStyle.primary if strategy == "STRIP" else discord.ButtonStyle.secondary,
            emoji="⚙️",
        )
        btn_strategy.callback = self._toggle_strategy
        row_toggles.add_item(btn_strategy)

        btn_bots = discord.ui.Button(
            label="Bots: IGNORE" if ignore_bots else "Bots: INCLUDE",
            style=discord.ButtonStyle.secondary,
            emoji="🤖",
        )
        btn_bots.callback = self._toggle_ignore_bots
        row_toggles.add_item(btn_bots)

        container.add_item(row_toggles)

        # Row 2: Custom Modals (Fallback Template & Custom Characters)
        row_modals = discord.ui.ActionRow()

        btn_fallback = discord.ui.Button(label="Edit Fallback Name", style=discord.ButtonStyle.secondary, emoji="✏️")
        btn_fallback.callback = self._open_fallback_modal
        row_modals.add_item(btn_fallback)

        btn_custom = discord.ui.Button(label="Custom Hoist Chars", style=discord.ButtonStyle.secondary, emoji="🔣")
        btn_custom.callback = self._open_custom_chars_modal
        row_modals.add_item(btn_custom)

        btn_reset = discord.ui.Button(label="Reset Defaults", style=discord.ButtonStyle.secondary, emoji="🔄")
        btn_reset.callback = self._reset_defaults
        row_modals.add_item(btn_reset)

        container.add_item(row_modals)

        # Row 3: Role Selector for Exempt Roles
        row_roles = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(
            placeholder="Select Exempt Roles (Max 5 roles excluded from dehoisting)...",
            min_values=0,
            max_values=5,
        )
        role_select.callback = self._on_exempt_roles_selected
        row_roles.add_item(role_select)
        container.add_item(row_roles)

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Use buttons above to run server scans, trigger batch dehoisting, or adjust automation settings"))
        self.add_item(container)

    # --- Callbacks ---

    async def _toggle_auto_dehoist(self, interaction: discord.Interaction):
        new_val = not self.data.get("auto_dehoist_enabled", False)
        self.data["auto_dehoist_enabled"] = new_val
        db = await self.get_db()
        if db:
            await db.update_dehoist_config(self.guild.id, auto_dehoist_enabled=new_val)
        await self.update_view(interaction)

    async def _toggle_strategy(self, interaction: discord.Interaction):
        curr = self.data.get("action_mode", "strip").lower()
        new_val = "replace" if curr == "strip" else "strip"
        self.data["action_mode"] = new_val
        db = await self.get_db()
        if db:
            await db.update_dehoist_config(self.guild.id, action_mode=new_val)
        await self.update_view(interaction)

    async def _toggle_ignore_bots(self, interaction: discord.Interaction):
        new_val = not self.data.get("ignore_bots", True)
        self.data["ignore_bots"] = new_val
        db = await self.get_db()
        if db:
            await db.update_dehoist_config(self.guild.id, ignore_bots=new_val)
        await self.update_view(interaction)

    async def _open_fallback_modal(self, interaction: discord.Interaction):
        current_val = self.data.get("fallback_name", "Dehoisted {username}")
        modal = DehoistFallbackModal(self, current_val)
        await interaction.response.send_modal(modal)

    async def _open_custom_chars_modal(self, interaction: discord.Interaction):
        current_val = self.data.get("custom_hoist_chars", "")
        modal = DehoistCustomCharsModal(self, current_val)
        await interaction.response.send_modal(modal)

    async def _reset_defaults(self, interaction: discord.Interaction):
        defaults = {
            "auto_dehoist_enabled": False,
            "action_mode": "strip",
            "fallback_name": "Dehoisted {username}",
            "custom_hoist_chars": "",
            "exempt_roles": [],
            "ignore_bots": True,
            "log_actions": True,
        }
        self.data.update(defaults)
        db = await self.get_db()
        if db:
            await db.update_dehoist_config(self.guild.id, **defaults)
        await self.update_view(interaction)

    async def _on_exempt_roles_selected(self, interaction: discord.Interaction):
        select = interaction.data.get("values", [])
        role_ids = [int(r) for r in select]
        self.data["exempt_roles"] = role_ids
        db = await self.get_db()
        if db:
            await db.update_dehoist_config(self.guild.id, exempt_roles=role_ids)
        await self.update_view(interaction)

    async def _on_single_user_clicked(self, interaction: discord.Interaction):
        modal = DehoistSingleUserModal(self)
        await interaction.response.send_modal(modal)

    async def _on_scan_clicked(self, interaction: discord.Interaction):
        scan_view = DehoistScanView(self.bot, self.author_id, self.guild, self.data, self)
        await interaction.response.edit_message(view=scan_view)

    async def _on_batch_clicked(self, interaction: discord.Interaction):
        confirm_view = DehoistBatchConfirmView(self.bot, self.author_id, self.guild, self.data, self)
        await interaction.response.edit_message(view=confirm_view)


# --- 2. Server Scan Audit View (Components V2 Only) ---
class DehoistScanView(ModernV2LayoutView):
    """
    Displays the non-destructive server-wide audit result using native Components V2 Containers.
    """

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        data: Dict[str, Any],
        parent_dashboard: DehoistDashboardView,
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = data
        self.parent_dashboard = parent_dashboard
        self.scan_results: Dict[str, Any] = {}
        self._run_scan()
        self.build_components()

    def _run_scan(self):
        bot_member = self.guild.me
        custom_chars = self.data.get("custom_hoist_chars", "")
        ignore_bots = self.data.get("ignore_bots", True)

        total_members = len(self.guild.members)
        hoisted_members: List[discord.Member] = []
        manageable_count = 0
        unmanageable_reasons: Dict[str, int] = Counter()
        char_distribution: Counter = Counter()

        for member in self.guild.members:
            name = member.nick or member.name
            first_char = get_hoist_char(name, custom_chars)
            if not first_char:
                continue

            hoisted_members.append(member)
            char_distribution[first_char] += 1

            is_hoisted_val, cleansed, skip_reason = check_member_dehoistable(
                member=member,
                bot_member=bot_member,
                config=self.data,
            )
            if skip_reason:
                unmanageable_reasons[skip_reason] += 1
            else:
                manageable_count += 1

        self.scan_results = {
            "total_members": total_members,
            "total_hoisted": len(hoisted_members),
            "manageable_count": manageable_count,
            "unmanageable_count": len(hoisted_members) - manageable_count,
            "unmanageable_reasons": unmanageable_reasons,
            "char_distribution": char_distribution,
            "hoisted_members": hoisted_members,
        }

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        header_text = f"### 🔍 Server Dehoist Audit — {self.guild.name}\n*Non-destructive analysis of hoisted nicknames across the server*"
        if self.guild.icon:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        total = self.scan_results["total_members"]
        hoisted = self.scan_results["total_hoisted"]
        manageable = self.scan_results["manageable_count"]
        unmanageable = self.scan_results["unmanageable_count"]

        # Top Characters Detected
        top_chars = self.scan_results["char_distribution"].most_common(6)
        if top_chars:
            top_chars_str = " • ".join([f"`{c}`: **{cnt}**" for c, cnt in top_chars])
        else:
            top_chars_str = "*None detected*"

        stats_text = (
            f"**Audit Statistics**\n"
            f"{EMOJI_REPLYCONT} **Total Members Scanned**: `{total:,}`\n"
            f"{EMOJI_REPLYCONT} **Hoisted Members Found**: `{hoisted:,}`\n"
            f"{EMOJI_REPLYCONT} **Ready to Dehoist (Manageable)**: `{manageable:,}`\n"
            f"{EMOJI_REPLY} **Unmanageable (Hierarchy / Owner / Exempt)**: `{unmanageable:,}`\n\n"
            f"**Most Common Hoist Characters**\n{top_chars_str}"
        )
        container.add_item(discord.ui.TextDisplay(stats_text))

        if unmanageable > 0:
            reasons_list = [f"• {reason}: **{count}**" for reason, count in self.scan_results["unmanageable_reasons"].items()]
            reasons_text = "**Hierarchy & Exemption Breakdown**:\n" + "\n".join(reasons_list)
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay(reasons_text))

        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()

        if manageable > 0:
            btn_dehoist = discord.ui.Button(label=f"Dehoist {manageable} Members Now", style=discord.ButtonStyle.danger, emoji="🧹")
            btn_dehoist.callback = self._on_start_batch_from_scan
            row.add_item(btn_dehoist)

        btn_rescan = discord.ui.Button(label="Re-Scan", style=discord.ButtonStyle.primary, emoji="🔄")
        btn_rescan.callback = self._on_rescan_clicked
        row.add_item(btn_rescan)

        btn_back = discord.ui.Button(label="Back to Dashboard", style=discord.ButtonStyle.secondary, emoji="⬅️")
        btn_back.callback = self._on_back_clicked
        row.add_item(btn_back)

        container.add_item(row)
        self.add_item(container)

    async def _on_rescan_clicked(self, interaction: discord.Interaction):
        self._run_scan()
        self.build_components()
        await interaction.response.edit_message(view=self)

    async def _on_start_batch_from_scan(self, interaction: discord.Interaction):
        confirm_view = DehoistBatchConfirmView(self.bot, self.author_id, self.guild, self.data, self.parent_dashboard)
        await interaction.response.edit_message(view=confirm_view)

    async def _on_back_clicked(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=self.parent_dashboard)


# --- 3. Batch Dehoist Confirmation View (Components V2 Only) ---
class DehoistBatchConfirmView(ModernV2LayoutView):
    """
    Safety confirmation container before initiating guild-wide batch dehoist.
    """

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        data: Dict[str, Any],
        parent_dashboard: DehoistDashboardView,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = data
        self.parent_dashboard = parent_dashboard
        self.build_components()

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Count manageable targets
        bot_member = self.guild.me
        manageable = 0
        total_hoisted = 0
        for member in self.guild.members:
            is_hoisted_val, cleansed, skip_reason = check_member_dehoistable(
                member=member,
                bot_member=bot_member,
                config=self.data,
            )
            if is_hoisted_val:
                total_hoisted += 1
                if not skip_reason:
                    manageable += 1

        strategy = self.data.get("action_mode", "strip").upper()
        est_seconds = int(manageable * 1.2)
        est_time_str = f"~{est_seconds} seconds" if est_seconds < 60 else f"~{est_seconds // 60}m {est_seconds % 60}s"

        header_text = f"### ⚠️ Confirm Batch Dehoist — {self.guild.name}\n*Please confirm before modifying member nicknames*"
        container.add_item(discord.ui.TextDisplay(header_text))
        container.add_item(discord.ui.Separator(visible=True))

        info_text = (
            f"You are about to batch dehoist all eligible hoisted members in **{self.guild.name}**.\n\n"
            f"{EMOJI_REPLYCONT} **Total Hoisted Detected**: `{total_hoisted:,}`\n"
            f"{EMOJI_REPLYCONT} **Members to be Renamed**: `{manageable:,}`\n"
            f"{EMOJI_REPLYCONT} **Cleansing Strategy**: `{strategy}`\n"
            f"{EMOJI_REPLY} **Estimated Processing Time**: `{est_time_str}` (Safe Rate-Limited Execution)\n\n"
            f"• Members with roles higher than or equal to Dexel will be safely skipped.\n"
            f"• You can cancel or stop the batch execution at any point."
        )
        container.add_item(discord.ui.TextDisplay(info_text))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()

        if manageable > 0:
            btn_confirm = discord.ui.Button(label=f"Start Batch Dehoist ({manageable} members)", style=discord.ButtonStyle.danger, emoji="✅")
            btn_confirm.callback = self._on_confirm_start
            row.add_item(btn_confirm)

        btn_cancel = discord.ui.Button(label="Cancel / Return", style=discord.ButtonStyle.secondary, emoji="❌")
        btn_cancel.callback = self._on_cancel
        row.add_item(btn_cancel)

        container.add_item(row)
        self.add_item(container)

    async def _on_confirm_start(self, interaction: discord.Interaction):
        progress_view = DehoistBatchProgressView(self.bot, self.author_id, self.guild, self.data, self.parent_dashboard)
        await interaction.response.edit_message(view=progress_view)
        asyncio.create_task(progress_view.run_batch_task(interaction))

    async def _on_cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=self.parent_dashboard)


# --- 4. Batch Progress & Summary View (Components V2 Only) ---
class DehoistBatchProgressView(ModernV2LayoutView):
    """
    Live real-time progress monitor for batch dehoisting, with emergency Stop button and summary container.
    """

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        data: Dict[str, Any],
        parent_dashboard: DehoistDashboardView,
    ):
        super().__init__(timeout=600)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.data = data
        self.parent_dashboard = parent_dashboard
        self.is_stopped = False
        self.is_completed = False
        self.renamed_count = 0
        self.skipped_count = 0
        self.failed_count = 0
        self.total_targets = 0
        self.current_index = 0
        self.message: Optional[discord.Message] = None
        self.build_components()

    def _render_progress_bar(self, current: int, total: int, length: int = 14) -> str:
        if total <= 0:
            return f"[{'░' * length}] 0%"
        pct = min(1.0, current / total)
        filled = int(round(length * pct))
        bar = "█" * filled + "░" * (length - filled)
        return f"[{bar}] {int(pct * 100)}%"

    def build_components(self):
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        if not self.is_completed:
            header_text = f"### 🧹 Batch Dehoisting in Progress — {self.guild.name}\n*Safely cleansing member nicknames with rate-limit pacing*"
            container.add_item(discord.ui.TextDisplay(header_text))
            container.add_item(discord.ui.Separator(visible=True))

            progress_bar = self._render_progress_bar(self.current_index, max(1, self.total_targets))
            status_text = (
                f"**Progress**: `{progress_bar}` (`{self.current_index}/{self.total_targets}`)\n\n"
                f"{EMOJI_REPLYCONT} **Successfully Renamed**: `{self.renamed_count:,}`\n"
                f"{EMOJI_REPLYCONT} **Skipped (Hierarchy / Exempt)**: `{self.skipped_count:,}`\n"
                f"{EMOJI_REPLY} **Failed / Errors**: `{self.failed_count:,}`"
            )
            container.add_item(discord.ui.TextDisplay(status_text))
            container.add_item(discord.ui.Separator(visible=True))

            row = discord.ui.ActionRow()
            btn_stop = discord.ui.Button(label="Stop / Cancel Batch", style=discord.ButtonStyle.danger, emoji="⏹️")
            btn_stop.callback = self._on_stop_clicked
            row.add_item(btn_stop)
            container.add_item(row)
        else:
            # Completed Summary
            header_text = f"### ✅ Batch Dehoist Completed — {self.guild.name}\n*Server member list sanitization complete*"
            container.add_item(discord.ui.TextDisplay(header_text))
            container.add_item(discord.ui.Separator(visible=True))

            summary_text = (
                f"**Batch Execution Summary**\n"
                f"{EMOJI_REPLYCONT} **Total Scanned**: `{self.total_targets:,}`\n"
                f"{EMOJI_REPLYCONT} **Successfully Renamed**: `{self.renamed_count:,}`\n"
                f"{EMOJI_REPLYCONT} **Skipped (Hierarchy / Exempt)**: `{self.skipped_count:,}`\n"
                f"{EMOJI_REPLY} **Failed / Errors**: `{self.failed_count:,}`\n\n"
                f"{'⚠️ *Batch was stopped early by administrator.*' if self.is_stopped else '🎉 *All eligible members were successfully cleansed!*'}"
            )
            container.add_item(discord.ui.TextDisplay(summary_text))
            container.add_item(discord.ui.Separator(visible=True))

            row = discord.ui.ActionRow()
            btn_back = discord.ui.Button(label="Return to Dashboard", style=discord.ButtonStyle.secondary, emoji="⬅️")
            btn_back.callback = self._on_return_dashboard
            row.add_item(btn_back)
            container.add_item(row)

        self.add_item(container)

    async def _on_stop_clicked(self, interaction: discord.Interaction):
        self.is_stopped = True
        await interaction.response.defer()

    async def _on_return_dashboard(self, interaction: discord.Interaction):
        await self.parent_dashboard.update_view(interaction)

    async def run_batch_task(self, interaction: discord.Interaction):
        bot_member = self.guild.me
        if not bot_member.guild_permissions.manage_nicknames:
            self.is_completed = True
            self.build_components()
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                pass
            return

        # Find all hoisted targets
        targets: List[Tuple[discord.Member, str]] = []
        for member in self.guild.members:
            is_hoisted_val, cleansed, skip_reason = check_member_dehoistable(
                member=member,
                bot_member=bot_member,
                config=self.data,
            )
            if is_hoisted_val:
                if skip_reason:
                    self.skipped_count += 1
                elif cleansed:
                    targets.append((member, cleansed))

        self.total_targets = len(targets)
        last_update_time = asyncio.get_event_loop().time()

        for idx, (member, new_nick) in enumerate(targets):
            if self.is_stopped:
                break

            self.current_index = idx + 1
            old_name = member.display_name

            try:
                deduplicator.mark_action(self.guild.id, member.id, "NICK_CHANGE")
                await member.edit(nick=new_nick, reason=f"Batch Dehoist by {interaction.user} ({interaction.user.id})")
                self.renamed_count += 1
            except (discord.Forbidden, discord.HTTPException):
                self.failed_count += 1
            except Exception:
                self.failed_count += 1

            # Throttle renames to prevent Discord 429 rate limit (1.2 seconds per user)
            await asyncio.sleep(1.2)

            # Update live UI every 3 items or 4 seconds
            now = asyncio.get_event_loop().time()
            if (idx + 1) % 3 == 0 or (now - last_update_time) >= 4.0 or (idx + 1) == self.total_targets:
                last_update_time = now
                self.build_components()
                try:
                    await interaction.edit_original_response(view=self)
                except Exception:
                    pass

        self.is_completed = True
        self.build_components()
        try:
            await interaction.edit_original_response(view=self)
        except Exception:
            pass

        # Record in mod_logs
        db = await self.parent_dashboard.get_db()
        if db and self.renamed_count > 0:
            try:
                await db.add_mod_log(
                    guild_id=self.guild.id,
                    target_id=0,
                    moderator_id=interaction.user.id,
                    action_type="BATCH-DEHOIST",
                    reason=f"Batch dehoisted {self.renamed_count} member(s). Skipped: {self.skipped_count}, Failed: {self.failed_count}",
                )
            except Exception:
                pass

        # Dispatch AutoLog
        log_container = create_v2_card_container(
            title="🛡️ Batch Dehoist Executed",
            description=(
                f"**Moderator**: {interaction.user.mention} (`{interaction.user.id}`)\n\n"
                f"{EMOJI_REPLYCONT} **Members Renamed**: `{self.renamed_count:,}`\n"
                f"{EMOJI_REPLYCONT} **Skipped (Hierarchy / Exempt)**: `{self.skipped_count:,}`\n"
                f"{EMOJI_REPLY} **Failed / Errors**: `{self.failed_count:,}`"
            ),
            accent_color=COLOR_DEFAULT,
        )
        log_view = ModernV2LayoutView()
        log_view.add_item(log_container)
        await AutoLogDispatcher.dispatch(self.bot, self.guild, "moderation", "automod", log_view)


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
