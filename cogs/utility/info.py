import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any
import discord
from discord import app_commands
from discord.ext import commands
from utils.image_generator import ImageGenerator
from utils.rate_limiter import command_cooldown
import hyperparams
from utils.ui import COLOR_DEFAULT, create_v2_card_view


class ProfileLayoutView(discord.ui.LayoutView):
    """Modern Components V2 multi-tab profile card."""

    def __init__(self, author_id: int, data: dict, timeout: float = 180.0):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.data = data
        self.current_tab = "overview"
        self._build_layout()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This menu is for the command caller.", ephemeral=True)
            return False
        return True

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # Header Title
        display_name = self.data["display_name"]
        container.add_item(discord.ui.TextDisplay(f"### 👤 User Profile — {display_name}"))

        # ActionRow with Tab Buttons (Inside Container)
        tab_row = discord.ui.ActionRow()
        tabs = [
            ("overview", "Overview", "👤"),
            ("about_memory", "About & Memory", "🧠"),
            ("server_info", "Server Info", "🏰"),
        ]
        for tab_key, tab_label, tab_emoji in tabs:
            style = discord.ButtonStyle.primary if tab_key == self.current_tab else discord.ButtonStyle.secondary
            btn = discord.ui.Button(label=tab_label, emoji=tab_emoji, style=style, custom_id=f"prof_tab_{tab_key}")
            btn.callback = self._make_tab_callback(tab_key)
            tab_row.add_item(btn)

        container.add_item(tab_row)
        container.add_item(discord.ui.Separator(visible=True))

        # Content based on current_tab
        content_text = self.data["tab_texts"].get(self.current_tab, "")
        container.add_item(discord.ui.TextDisplay(content_text))

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Dexel Profiles • Click tabs above to switch views"))

        self.add_item(container)

    def _make_tab_callback(self, tab_key: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("This menu is for the command caller.", ephemeral=True)
                return
            self.current_tab = tab_key
            self._build_layout()
            await interaction.response.edit_message(view=self)
        return callback


class Info(commands.Cog):
    """User and server utility info cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.image_gen = ImageGenerator()

    @app_commands.command(name="setabout", description="Set your custom plain text 'About Me' bio.")
    @command_cooldown(1, 3.0)
    @app_commands.describe(about="Your bio text (up to 500 characters)")
    async def setabout(
        self,
        interaction: discord.Interaction,
        about: str,
    ) -> None:
        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database unavailable.")
            return

        clean_about = about.strip()
        if len(clean_about) > 500:
            await interaction.response.send_message("Bio cannot exceed 500 characters.")
            return

        await db.set_user_about_me(interaction.user.id, clean_about)

        view = create_v2_card_view(
            title="About Me Updated",
            description=clean_about,
            footer="Your bio will now appear on your /profile card!",
            accent_color=COLOR_DEFAULT,
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="profile", description="View your profile or someone else's.")
    @command_cooldown(1, 3.0)
    @app_commands.describe(user="The user to view (defaults to yourself)")
    async def profile(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used in a server.")
            return

        await interaction.response.defer()

        target_user = user or (interaction.user if isinstance(interaction.user, discord.Member) else None)
        if not target_user:
            await interaction.followup.send("User not found.")
            return

        member = interaction.guild.get_member(target_user.id) or target_user

        try:
            full_user = await self.bot.fetch_user(member.id)
        except discord.HTTPException:
            full_user = member  # type: ignore

        # Fetch database-backed profile data
        about_me = "No 'About Me' set yet. Use `/setabout` to set one!"
        user_memory = "No AI memories recorded yet."
        user_cmd_count = 0
        db = getattr(self.bot, "db_manager", None)
        if db:
            fetched_about = await db.get_user_about_me(member.id)
            if fetched_about:
                about_me = fetched_about

            fetched_memory = await db.get_user_memory(member.id)
            if fetched_memory:
                user_memory = fetched_memory

            user_cmd_count = await db.get_user_command_stats(member.id)

        avatar_url = member.display_avatar.url
        banner_url = full_user.banner.url if getattr(full_user, "banner", None) else None

        # Status
        status_map = {
            discord.Status.online: "🟢 Online",
            discord.Status.idle: "🌙 Idle",
            discord.Status.dnd: "⛔ Do Not Disturb",
            discord.Status.offline: "⚫ Offline / Invisible",
        }
        status_text = status_map.get(getattr(member, "status", discord.Status.offline), "Unknown")

        # Badges
        flag_labels = {
            "staff": "Discord Staff",
            "partner": "Partner",
            "hypesquad": "HypeSquad Events",
            "hypesquad_bravery": "HypeSquad Bravery",
            "hypesquad_brilliance": "HypeSquad Brilliance",
            "hypesquad_balance": "HypeSquad Balance",
            "bug_hunter": "Bug Hunter",
            "bug_hunter_level_2": "Bug Hunter (Gold)",
            "early_supporter": "Early Supporter",
            "verified_bot_developer": "Verified Bot Developer",
            "active_developer": "Active Developer",
            "discord_certified_moderator": "Certified Moderator",
        }
        badges = [flag_labels[flag] for flag, value in member.public_flags if value and flag in flag_labels]
        badges_text = ", ".join(badges) if badges else "None"

        # Accent color
        accent_color = getattr(full_user, "accent_color", None)
        accent_text = str(accent_color) if accent_color else "Not set"

        # Account type
        if member.bot:
            account_type = "🤖 Bot Account"
        elif getattr(member, "system", False):
            account_type = "⚙️ System Account"
        else:
            account_type = "👤 User Account"

        # Activity
        activity_text = "None"
        activities = getattr(member, "activities", [])
        if activities:
            act = activities[0]
            if isinstance(act, discord.Spotify):
                activity_text = f"🎵 Listening to **{act.title}** by {act.artist}"
            elif isinstance(act, discord.Streaming):
                activity_text = f"📡 Streaming **{act.name}**"
            elif isinstance(act, discord.CustomActivity):
                activity_text = f"💬 {act.name}" if act.name else "Custom status"
            elif isinstance(act, discord.Game):
                activity_text = f"🎮 Playing **{act.name}**"
            elif isinstance(act, discord.Activity):
                activity_text = f"🕹️ {act.name}"

        # Join position
        joined_members = sorted((m for m in interaction.guild.members if m.joined_at), key=lambda m: m.joined_at)  # type: ignore
        try:
            join_position = f"#{joined_members.index(member) + 1}"
        except ValueError:
            join_position = "Unknown"

        # Boosting
        boosting_text = (
            f"Yes — since <t:{int(member.premium_since.timestamp())}:D>"
            if getattr(member, "premium_since", None)
            else "Not boosting"
        )

        # Roles
        member_roles = getattr(member, "roles", [])
        roles = sorted((r for r in member_roles if r != interaction.guild.default_role), key=lambda r: r.position, reverse=True) if member_roles else []
        roles_text = ", ".join(r.mention for r in roles) if roles else "None"
        if len(roles_text) > 1024:
            roles_text = roles_text[:1000] + "… (truncated)"

        # Permissions
        perms = getattr(member, "guild_permissions", None)
        if perms and perms.administrator:
            perms_text = "Administrator (implies all permissions)"
        elif perms:
            granted = [name.replace("_", " ").title() for name, value in perms if value]
            perms_text = ", ".join(granted) if granted else "None"
            if len(perms_text) > 1024:
                perms_text = perms_text[:1000] + "… (truncated)"
        else:
            perms_text = "None"

        top_role = getattr(member, "top_role", None)
        top_color = top_role.color if (top_role and getattr(top_role, "color", None) is not None) else COLOR_DEFAULT
        embed_color = top_color if top_color.value != 0 else COLOR_DEFAULT
        display_name = getattr(member, "global_name", None) or member.name
        created_ts = int(member.created_at.timestamp()) if hasattr(member, "created_at") else 0

        # Activity Tracking Stats (Users Only)
        active_tier_str = "None"
        activity_rank_str = "Unranked"
        progress_str = "N/A"
        activity_breakdown_str = "N/A"
        current_tier_name: Optional[str] = None
        next_tier_name: Optional[str] = None
        next_tier_req = 0.0
        rank_num: Optional[int] = None
        total_ranked = 0
        u_pts = 0.0
        w_days = 7
        msg_count = 0
        vc_minutes = 0

        if not member.bot:
            from utils.activity_cache import activity_cache, point_weight
            guild_id = interaction.guild.id
            settings = activity_cache.get_settings(guild_id)
            w_days = settings.get("activity_window_days", 7)
            u_pts = activity_cache.get_user_total_points(guild_id, member.id, w_days)

            breakdown = activity_cache.get_user_points_breakdown(guild_id, member.id, w_days)
            msg_count = int(breakdown.get("message", 0))
            vc_minutes = int(breakdown.get("voice", 0))
            vc_hours, vc_rem = divmod(vc_minutes, 60)
            vc_str = f"{vc_hours}h {vc_rem}m" if vc_hours > 0 else f"{vc_rem}m"
            activity_breakdown_str = (
                f"{msg_count:,} messages ({msg_count * point_weight('message'):,.0f} pts) & "
                f"{vc_str} voice ({vc_minutes * point_weight('voice'):,.0f} pts) — last {w_days} days"
            )

            role_tiers = sorted(activity_cache.role_tiers.get(guild_id, {}).items(), key=lambda x: x[1])
            next_tier_req = 0.0

            for r_id, r_req in role_tiers:
                if u_pts >= r_req:
                    r_obj = interaction.guild.get_role(r_id)
                    if r_obj:
                        active_tier_str = f"{r_obj.mention} ({r_req:,} pts)"
                        current_tier_name = r_obj.name
                elif u_pts < r_req and next_tier_req == 0.0:
                    next_tier_req = float(r_req)
                    r_obj = interaction.guild.get_role(r_id)
                    next_tier_name = r_obj.name if r_obj else None

            if next_tier_req > 0:
                pct = min(1.0, max(0.0, u_pts / next_tier_req))
                filled = int(round(pct * 10))
                bar_str = "█" * filled + "░" * (10 - filled)
                progress_str = f"`[{bar_str}]` {int(pct * 100)}% ({u_pts:,.0f} / {next_tier_req:,.0f} pts)"
            elif role_tiers:
                progress_str = f"`[██████████]` 100% ({u_pts:,.0f} pts — Max Tier)"
            else:
                progress_str = f"**{u_pts:,.0f} pts** (No role tiers set)"

            lb_data = activity_cache.get_guild_leaderboard(guild_id, w_days)
            total_ranked = len(lb_data)
            for r_idx, (uid, _, _) in enumerate(lb_data, start=1):
                if uid == member.id:
                    rank_num = r_idx
                    activity_rank_str = f"#{r_idx} of {len(lb_data)}"
                    break

        from utils.ui import EMOJI_REPLY, EMOJI_REPLYCONT

        # Fetch Token Usage
        token_info = {"tokens_used": 0, "max_limit": hyperparams.USER_DAILY_TOKEN_LIMIT}
        if db and hasattr(db, "get_daily_token_usage"):
            token_info = await db.get_daily_token_usage(member.id)

        t_used = token_info["tokens_used"]
        t_max = token_info["max_limit"]
        t_pct = min(100, int((t_used / t_max) * 100))
        t_filled = min(10, int(round((t_used / t_max) * 10)))
        t_bar = f"`[{'█' * t_filled}{'░' * (10 - t_filled)}]` {t_pct}%"
        from datetime import datetime, timezone, timedelta
        t_midnight = int(((datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)).timestamp())
        token_display_str = (
            f"{EMOJI_REPLYCONT} **Used**: `{t_used:,}` / `{t_max:,}` tokens\n"
            f"{EMOJI_REPLYCONT} **Progress**: {t_bar}\n"
            f"{EMOJI_REPLY} **Resets**: <t:{t_midnight}:R>"
        )

        # --- TAB 1: OVERVIEW ---
        overview_lines = [
            f"{EMOJI_REPLYCONT} **Nickname:** {member.nick or 'None'}",
            f"{EMOJI_REPLYCONT} **User ID:** `{member.id}`",
            f"{EMOJI_REPLYCONT} **Account Created:** <t:{created_ts}:D>",
            f"{EMOJI_REPLYCONT} **Status:** {status_text}",
            f"{EMOJI_REPLYCONT} **Account Type:** {account_type}",
            f"{EMOJI_REPLYCONT} **Accent Color:** {accent_text}",
        ]
        if not member.bot:
            overview_lines.extend([
                f"{EMOJI_REPLYCONT} **Commands Executed:** `{user_cmd_count:,}` commands",
                f"{EMOJI_REPLYCONT} **Active Tier:** {active_tier_str}",
                f"{EMOJI_REPLYCONT} **Activity Position:** {activity_rank_str}",
                f"{EMOJI_REPLYCONT} **Activity Breakdown:** {activity_breakdown_str}",
                f"{EMOJI_REPLYCONT} **Tier Progress:** {progress_str}",
            ])
        overview_lines.append(f"{EMOJI_REPLYCONT} **Badges:** {badges_text}")
        overview_lines.append(f"{EMOJI_REPLYCONT} **Current Activity:** {activity_text}")
        about_snippet = about_me if len(about_me) <= 300 else about_me[:297] + "..."
        overview_lines.append(f"{EMOJI_REPLY} **About Me:** {about_snippet}")

        # --- TAB 2: ABOUT & MEMORY ---
        about_lines = [
            f"**About Me (Bio)**\n{about_me}\n",
        ]
        if not member.bot:
            about_lines.append(f"**Daily AI Token Quota**\n{token_display_str}\n")
        memory_formatted = user_memory if len(user_memory) <= 1024 else user_memory[:1020] + "..."
        about_lines.append(f"**AI Memory Document**\n{memory_formatted}")

        # Invite Tracking Stats
        invite_str = "0 net (No invites yet)"
        if db and hasattr(db, "get_user_invites"):
            user_inv = await db.get_user_invites(interaction.guild.id, member.id)
            net_inv = user_inv.get("net", 0)
            reg_inv = user_inv.get("regular", 0)
            left_inv = user_inv.get("leaves", 0)
            fake_inv = user_inv.get("fakes", 0)
            if reg_inv > 0:
                rank_num, _ = await db.get_user_invite_rank(interaction.guild.id, member.id)
                rank_tag = f" • Rank #{rank_num}" if rank_num > 0 else ""
                invite_str = f"**{net_inv:+}** net `({reg_inv} reg, {left_inv} left, {fake_inv} fake)`{rank_tag}"

        # --- TAB 3: SERVER INFO ---
        server_lines = [
            f"{EMOJI_REPLYCONT} **Join Position:** {join_position}",
        ]
        if not member.bot:
            server_lines.extend([
                f"{EMOJI_REPLYCONT} **Activity Rank:** {activity_rank_str}",
                f"{EMOJI_REPLYCONT} **Active Tier:** {active_tier_str}",
                f"{EMOJI_REPLYCONT} **Tier Progress:** {progress_str}",
                f"{EMOJI_REPLYCONT} **Server Invites:** {invite_str}",
            ])
        server_lines.append(f"{EMOJI_REPLYCONT} **Boosting:** {boosting_text}")
        if hasattr(member, "joined_at") and member.joined_at:
            server_lines.append(f"{EMOJI_REPLYCONT} **Joined Server:** <t:{int(member.joined_at.timestamp())}:D>")
        server_lines.append(f"{EMOJI_REPLYCONT} **Roles:** {roles_text}")
        server_lines.append(f"{EMOJI_REPLY} **Key Permissions:** {perms_text}")

        profile_data = {
            "display_name": display_name,
            "tab_texts": {
                "overview": "**Overview**\n" + "\n".join(overview_lines),
                "about_memory": "\n".join(about_lines),
                "server_info": "**Server Details**\n" + "\n".join(server_lines),
            },
        }

        view = ProfileLayoutView(author_id=interaction.user.id, data=profile_data)

        # Activity rank banner (non-bot members); profile still sends text-only on any failure
        banner_file: Optional[discord.File] = None
        if not member.bot:
            try:
                banner_buf = await asyncio.wait_for(
                    self.image_gen.generate_rank_card(
                        member,
                        tier_name=current_tier_name,
                        next_tier_name=next_tier_name,
                        next_tier_req=next_tier_req if next_tier_req > 0 else None,
                        points=u_pts,
                        window_days=w_days,
                        rank=rank_num,
                        total_ranked=total_ranked,
                        message_count=msg_count,
                        voice_minutes=vc_minutes,
                        guild_name=interaction.guild.name,
                        accent_color=f"#{int(embed_color):06X}",
                    ),
                    timeout=5.0,
                )
                banner_file = discord.File(banner_buf, filename="rank_banner.png")
            except Exception:
                banner_file = None

        if banner_file:
            await interaction.followup.send(view=view, file=banner_file)
        else:
            await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Info(bot))
