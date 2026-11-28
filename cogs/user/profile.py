import asyncio
import io
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
import discord
from discord import app_commands
from discord.ext import commands
from utils.image_generator import ImageGenerator
from utils.decorators import require_bot_in_guild
from utils.rate_limiter import command_cooldown
from utils.ui import ModernV2LayoutView, COLOR_DEFAULT, create_v2_card_view

logger = logging.getLogger("dexel.profile")


class EditAboutMeModal(discord.ui.Modal, title="Edit About Me Bio"):
    def __init__(self, profile_view: "ProfileView", current_about: str) -> None:
        super().__init__()
        self.profile_view = profile_view
        default_val = current_about if current_about != "No 'About Me' set yet. Click 'Edit About Me' below to set one!" else ""
        self.about_input = discord.ui.TextInput(
            label="About Me Bio",
            style=discord.TextStyle.paragraph,
            placeholder="Tell others about yourself (up to 500 chars)...",
            default=default_val,
            max_length=500,
            required=False,
        )
        self.add_item(self.about_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        clean_about = self.about_input.value.strip()
        db = getattr(self.profile_view.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        await db.set_user_about_me(self.profile_view.member.id, clean_about)

        # Update cached sections in the profile view
        disp_about = clean_about if clean_about else "No 'About Me' set yet. Click 'Edit About Me' below to set one!"
        if "about_memory" in self.profile_view.cached_sections:
            self.profile_view.cached_sections["about_memory"]["about_me"] = disp_about
        if "overview" in self.profile_view.cached_sections:
            snippet = clean_about if len(clean_about) <= 250 else clean_about[:247] + "..."
            self.profile_view.cached_sections["overview"]["about_snippet"] = snippet if snippet else "No bio set yet."

        self.profile_view.build_components()
        files = self.profile_view._get_current_attachments()

        try:
            if hasattr(self.profile_view, "message") and self.profile_view.message:
                await self.profile_view.message.edit(view=self.profile_view, attachments=files)
            elif interaction.message:
                await interaction.message.edit(view=self.profile_view, attachments=files)
        except Exception as e:
            logger.debug(f"Failed to edit profile view after bio update: {e}")

        await interaction.response.send_message("✅ **About Me bio updated!**", ephemeral=True)


class PromptMemoryModal(discord.ui.Modal, title="Edit AI Memory Profile"):
    def __init__(self, profile_view: "ProfileView") -> None:
        super().__init__()
        self.profile_view = profile_view
        self.prompt_input = discord.ui.TextInput(
            label="Instruction for AI Memory Synthesizer",
            style=discord.TextStyle.paragraph,
            placeholder="e.g. Remember that I prefer Python and Rust, and I'm building a Discord bot.",
            max_length=1000,
            required=True,
        )
        self.add_item(self.prompt_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        user_prompt = self.prompt_input.value.strip()
        db = getattr(self.profile_view.bot, "db_manager", None)
        if not db:
            await interaction.followup.send("Database service unavailable.", ephemeral=True)
            return

        from utils.memory_manager import prompt_update_memory
        from utils.llm import LLMHelper

        llm = getattr(self.profile_view.bot, "llm", None)
        if not llm:
            try:
                llm = LLMHelper()
            except Exception:
                llm = None

        if not llm:
            await interaction.followup.send("AI synthesis service unavailable. Please try again shortly.", ephemeral=True)
            return

        current_memory = await db.get_user_memory(self.profile_view.member.id) or ""
        new_memory = await prompt_update_memory(
            llm_instance=llm,
            db=db,
            user_id=self.profile_view.member.id,
            user_prompt=user_prompt,
            current_memory=current_memory,
        )

        disp_memory = new_memory if new_memory.strip() else "No AI memories recorded yet."
        if "about_memory" in self.profile_view.cached_sections:
            self.profile_view.cached_sections["about_memory"]["user_memory"] = disp_memory

        self.profile_view.build_components()
        files = self.profile_view._get_current_attachments()

        try:
            if hasattr(self.profile_view, "message") and self.profile_view.message:
                await self.profile_view.message.edit(view=self.profile_view, attachments=files)
            elif interaction.message:
                await interaction.message.edit(view=self.profile_view, attachments=files)
        except Exception as e:
            logger.debug(f"Failed to edit profile view after memory update: {e}")

        await interaction.followup.send("🧠 **AI memory profile updated via synthesizer!**", ephemeral=True)


class ProfileView(ModernV2LayoutView):
    """Interactive Components V2 user profile viewer with on-demand lazy loading."""

    def __init__(
        self,
        author_id: int,
        member: discord.Member,
        guild: discord.Guild,
        full_user: discord.User | discord.Member,
        bot: commands.Bot,
        image_gen: ImageGenerator,
        overview_data: Dict[str, Any],
        timeout: float = 600.0,
    ):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.member = member
        self.guild = guild
        self.full_user = full_user
        self.bot = bot
        self.image_gen = image_gen
        self.current_section = "overview"
        self.cached_sections: Dict[str, Dict[str, Any]] = {"overview": overview_data}
        self.cached_images: Dict[str, bytes] = {}
        self.message: Optional[discord.Message] = None
        self.build_components()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This profile menu is for the command caller.", ephemeral=True)
            return False
        return True

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container()  # Clean native container (no accent color)

        # Header Section with Avatar Thumbnail
        header_text = f"### User Profile • {self.member.display_name}\n*@{self.member.name}*"
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(header_text),
                accessory=discord.ui.Thumbnail(self.member.display_avatar.url),
            )
        )
        container.add_item(discord.ui.Separator(visible=True))

        # Navigation Select Menu
        row_select = discord.ui.ActionRow()
        menu = discord.ui.Select(
            placeholder="Choose Profile Section...",
            options=[
                discord.SelectOption(
                    label="Overview",
                    value="overview",
                    emoji="👤",
                    description="Identity, status, badges & quick bio",
                    default=(self.current_section == "overview"),
                ),
                discord.SelectOption(
                    label="Activity & Rank",
                    value="activity",
                    emoji="📈",
                    description="Points, leaderboard rank & activity card",
                    default=(self.current_section == "activity"),
                ),
                discord.SelectOption(
                    label="About & AI Memory",
                    value="about_memory",
                    emoji="🧠",
                    description="Full bio, daily AI token limits & memory",
                    default=(self.current_section == "about_memory"),
                ),
                discord.SelectOption(
                    label="Server Details",
                    value="server_info",
                    emoji="🏰",
                    description="Join position, server invites, roles & perms",
                    default=(self.current_section == "server_info"),
                ),
                discord.SelectOption(
                    label="Music Profile",
                    value="music",
                    emoji="🎵",
                    description="Listening stats, top tracks, friends & music card",
                    default=(self.current_section == "music"),
                ),
            ],
            custom_id="profile_section_select",
        )
        menu.callback = self._on_select_section
        row_select.add_item(menu)
        container.add_item(row_select)
        container.add_item(discord.ui.Separator(visible=True))

        # -------------------------------------------------------------
        # SECTION 1: OVERVIEW (Cleanly grouped with separator lines)
        # -------------------------------------------------------------
        if self.current_section == "overview":
            d = self.cached_sections.get("overview", {})

            # Block 1: Identity & Status
            id_lines = d.get("identity_lines", [])
            if id_lines:
                container.add_item(discord.ui.TextDisplay("**Identity & Status**\n" + "\n".join(id_lines)))
                container.add_item(discord.ui.Separator(visible=True))

            # Block 2: Activity & Stats
            activity_lines = d.get("activity_lines", [])
            if activity_lines:
                container.add_item(discord.ui.TextDisplay("**Activity & Stats**\n" + "\n".join(activity_lines)))
                container.add_item(discord.ui.Separator(visible=True))

            # Block 3: About Me Quote
            about_snippet = d.get("about_snippet", "No bio set yet.")
            container.add_item(discord.ui.TextDisplay(f"**About Me**\n*{about_snippet}*"))

        # -------------------------------------------------------------
        # SECTION 2: ACTIVITY & RANK (Lazy loaded on demand)
        # -------------------------------------------------------------
        elif self.current_section == "activity":
            d = self.cached_sections.get("activity", {})
            act_lines = d.get("activity_lines", [])
            if act_lines:
                container.add_item(discord.ui.TextDisplay("**Server Activity & Points**\n" + "\n".join(act_lines)))
                container.add_item(discord.ui.Separator(visible=True))

            if "activity" in self.cached_images:
                container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://rank_banner.png")))

        # -------------------------------------------------------------
        # SECTION 3: ABOUT & AI MEMORY (Lazy loaded on demand)
        # -------------------------------------------------------------
        elif self.current_section == "about_memory":
            d = self.cached_sections.get("about_memory", {})
            about_full = d.get("about_me", "No 'About Me' set yet.")
            token_str = d.get("token_display_str", "")
            memory_doc = d.get("user_memory", "No AI memories recorded yet.")

            container.add_item(discord.ui.TextDisplay(f"**About Me (Bio)**\n{about_full}"))
            container.add_item(discord.ui.Separator(visible=True))

            if token_str:
                container.add_item(discord.ui.TextDisplay(f"**Daily AI Token Quota**\n{token_str}"))
                container.add_item(discord.ui.Separator(visible=True))

            display_doc = memory_doc
            if len(display_doc) > 3500:
                display_doc = display_doc[:3500] + "\n\n*(Truncated to fit Discord)*"

            if self.author_id == self.member.id:
                container.add_item(discord.ui.TextDisplay(f"**AI Memory Profile**\n{display_doc}"))

            # Only profile owner viewing their own profile can edit bio & AI memory
            if self.author_id == self.member.id:
                container.add_item(discord.ui.Separator(visible=True))
                row_actions = discord.ui.ActionRow()

                btn_bio = discord.ui.Button(
                    label="Edit Bio",
                    style=discord.ButtonStyle.secondary,
                    emoji="✏️",
                    custom_id="btn_profile_edit_bio",
                )
                btn_bio.callback = self._on_edit_about_click
                row_actions.add_item(btn_bio)

                btn_mem = discord.ui.Button(
                    label="Edit Memory",
                    style=discord.ButtonStyle.primary,
                    emoji="🧠",
                    custom_id="btn_profile_edit_memory",
                )
                btn_mem.callback = self._on_edit_memory_click
                row_actions.add_item(btn_mem)

                btn_clear = discord.ui.Button(
                    label="Clear Memory",
                    style=discord.ButtonStyle.danger,
                    emoji="🗑️",
                    custom_id="btn_profile_clear_memory",
                )
                btn_clear.callback = self._on_clear_memory_click
                row_actions.add_item(btn_clear)

                container.add_item(row_actions)

        # -------------------------------------------------------------
        # SECTION 4: SERVER DETAILS (Lazy loaded on demand)
        # -------------------------------------------------------------
        elif self.current_section == "server_info":
            d = self.cached_sections.get("server_info", {})
            membership_lines = d.get("membership_lines", [])
            roles_text = d.get("roles_text", "None")
            roles_count = d.get("roles_count", 0)
            perms_text = d.get("perms_text", "None")

            if membership_lines:
                container.add_item(discord.ui.TextDisplay("**Server Membership**\n" + "\n".join(membership_lines)))
                container.add_item(discord.ui.Separator(visible=True))

            container.add_item(discord.ui.TextDisplay(f"**Roles ({roles_count})**\n{roles_text}"))
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay(f"**Key Permissions**\n{perms_text}"))

        # -------------------------------------------------------------
        # SECTION 5: MUSIC PROFILE (Lazy loaded on demand)
        # -------------------------------------------------------------
        elif self.current_section == "music":
            d = self.cached_sections.get("music", {})
            summary_lines = d.get("summary_lines", [])
            track_lines = d.get("track_lines", [])

            if summary_lines:
                container.add_item(discord.ui.TextDisplay("**Listening Profile**\n" + "\n".join(summary_lines)))
                container.add_item(discord.ui.Separator(visible=True))

            if track_lines:
                container.add_item(discord.ui.TextDisplay("**Top Tracks**\n" + "\n".join(track_lines)))
                container.add_item(discord.ui.Separator(visible=True))
            elif not summary_lines:
                container.add_item(discord.ui.TextDisplay("*No music listening records found yet. Stream tracks with `/play`!*"))
                container.add_item(discord.ui.Separator(visible=True))

            if "music" in self.cached_images:
                container.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://music_card.png")))

        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Select a section above to view detailed statistics."))
        self.add_item(container)

    def _get_current_attachments(self) -> List[discord.File]:
        """Returns the file attachment for the active section if present in cache."""
        if self.current_section == "activity" and "activity" in self.cached_images:
            return [discord.File(io.BytesIO(self.cached_images["activity"]), filename="rank_banner.png")]
        elif self.current_section == "music" and "music" in self.cached_images:
            return [discord.File(io.BytesIO(self.cached_images["music"]), filename="music_card.png")]
        return []

    async def _on_select_section(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("This profile menu is for the command caller.", ephemeral=True)
            return

        values = interaction.data.get("values", [])
        if not values:
            await interaction.response.defer()
            return

        target_section = values[0]
        self.current_section = target_section

        # If section is not yet cached, defer and load lazily
        if target_section not in self.cached_sections:
            await interaction.response.defer()
            await self._load_section(target_section)
            self.build_components()
            files = self._get_current_attachments()
            try:
                await interaction.edit_original_response(view=self, attachments=files)
            except Exception as e:
                logger.debug(f"Failed to edit profile response: {e}")
        else:
            self.build_components()
            files = self._get_current_attachments()
            try:
                await interaction.response.edit_message(view=self, attachments=files)
            except Exception as e:
                logger.debug(f"Failed to edit profile message: {e}")

    async def _on_edit_about_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id or self.author_id != self.member.id:
            await interaction.response.send_message("You can only edit bio on your own profile.", ephemeral=True)
            return
        d = self.cached_sections.get("about_memory", {})
        current_about = d.get("about_me", "")
        modal = EditAboutMeModal(profile_view=self, current_about=current_about)
        await interaction.response.send_modal(modal)

    async def _on_edit_memory_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id or self.author_id != self.member.id:
            await interaction.response.send_message("You can only edit AI memory on your own profile.", ephemeral=True)
            return
        modal = PromptMemoryModal(profile_view=self)
        await interaction.response.send_modal(modal)

    async def _on_clear_memory_click(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id or self.author_id != self.member.id:
            await interaction.response.send_message("You can only clear memory on your own profile.", ephemeral=True)
            return

        db = getattr(self.bot, "db_manager", None)
        if not db:
            await interaction.response.send_message("Database service unavailable.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        await db.set_user_memory(self.member.id, "")
        try:
            from utils.ai_cache import ai_cache
            ai_cache.update_cached_user_memory(self.member.id, "")
        except Exception:
            pass

        if "about_memory" in self.cached_sections:
            self.cached_sections["about_memory"]["user_memory"] = "No AI memories recorded yet."

        self.build_components()
        files = self._get_current_attachments()

        try:
            if hasattr(self, "message") and self.message:
                await self.message.edit(view=self, attachments=files)
            elif interaction.message:
                await interaction.message.edit(view=self, attachments=files)
        except Exception as e:
            logger.debug(f"Failed to edit profile view after clearing memory: {e}")

        await interaction.followup.send("🗑️ **AI memory profile cleared.**", ephemeral=True)


    async def _load_section(self, section: str) -> None:
        """Lazily fetches database records and generates graphics for a specific profile section."""
        db = getattr(self.bot, "db_manager", None)

        if section == "activity":
            from utils.activity_cache import activity_cache
            guild_id = self.guild.id
            settings = activity_cache.get_settings(guild_id)
            w_days = settings.get("activity_window_days", 7)
            u_pts = activity_cache.get_user_total_points(guild_id, self.member.id, w_days)

            breakdown = activity_cache.get_user_points_breakdown(guild_id, self.member.id, w_days)
            msg_pts = breakdown.get("message", 0.0)
            vc_pts = breakdown.get("voice", 0.0)
            breakdown_str = f"**{msg_pts:,.0f}** text pts & **{vc_pts:,.0f}** voice pts (last {w_days}d)"

            active_tier_str = "None"
            current_tier_name: Optional[str] = None
            next_tier_name: Optional[str] = None
            next_tier_req = 0.0

            role_tiers = sorted(activity_cache.role_tiers.get(guild_id, {}).items(), key=lambda x: x[1])
            for r_id, r_req in role_tiers:
                if u_pts >= r_req:
                    r_obj = self.guild.get_role(r_id)
                    if r_obj:
                        active_tier_str = f"{r_obj.mention} ({r_req:,} pts)"
                        current_tier_name = r_obj.name
                elif u_pts < r_req and next_tier_req == 0.0:
                    next_tier_req = float(r_req)
                    r_obj = self.guild.get_role(r_id)
                    next_tier_name = r_obj.name if r_obj else None

            if next_tier_req > 0:
                pct = min(1.0, max(0.0, u_pts / next_tier_req))
                filled = int(round(pct * 10))
                bar_str = "█" * filled + "░" * (10 - filled)
                progress_str = f"`[{bar_str}]` {int(pct * 100)}% ({u_pts:,.0f} / {next_tier_req:,.0f} pts)"
            elif role_tiers:
                progress_str = f"`[██████████]` 100% ({u_pts:,.0f} pts • Max Tier)"
            else:
                progress_str = f"**{u_pts:,.0f} pts** (No role tiers configured)"

            lb_data = activity_cache.get_guild_leaderboard(guild_id, w_days)
            total_ranked = len(lb_data)
            rank_num = None
            activity_rank_str = "Unranked"
            for r_idx, (uid, _, _) in enumerate(lb_data, start=1):
                if uid == self.member.id:
                    rank_num = r_idx
                    activity_rank_str = f"#{r_idx} of {total_ranked}"
                    break

            lines = [
                f"• **Leaderboard Rank:** {activity_rank_str}",
                f"• **Active Role Tier:** {active_tier_str}",
                f"• **Tier Progress:** {progress_str}",
                f"• **Score Breakdown:** {breakdown_str}",
            ]
            self.cached_sections["activity"] = {"activity_lines": lines}

            # Generate Rank Banner if not a bot
            if not self.member.bot and "activity" not in self.cached_images:
                try:
                    top_role = getattr(self.member, "top_role", None)
                    top_color = top_role.color if (top_role and getattr(top_role, "color", None) is not None) else COLOR_DEFAULT
                    accent_hex = f"#{int(top_color if top_color.value != 0 else COLOR_DEFAULT):06X}"

                    banner_buf = await asyncio.wait_for(
                        self.image_gen.generate_rank_card(
                            self.member,
                            tier_name=current_tier_name,
                            next_tier_name=next_tier_name,
                            next_tier_req=next_tier_req if next_tier_req > 0 else None,
                            points=u_pts,
                            window_days=w_days,
                            rank=rank_num,
                            total_ranked=total_ranked,
                            message_count=0,
                            voice_minutes=0,
                            guild_name=self.guild.name,
                            accent_color=accent_hex,
                        ),
                        timeout=5.0,
                    )
                    self.cached_images["activity"] = banner_buf.getvalue()
                except Exception as e:
                    logger.debug(f"Failed to generate rank card: {e}")

        elif section == "about_memory":
            about_me = "No 'About Me' set yet. Click 'Edit About Me' below to set one!"
            user_memory = "No AI memories recorded yet."
            token_display_str = ""

            if db:
                fetched_about = await db.get_user_about_me(self.member.id)
                if fetched_about:
                    about_me = fetched_about

                # The AI memory and AI usage are private: only shown to the member themselves.
                is_self = self.author_id == self.member.id
                fetched_memory = await db.get_user_memory(self.member.id) if is_self else None
                if fetched_memory:
                    user_memory = fetched_memory

                if is_self and hasattr(db, "get_daily_token_usage") and not self.member.bot:
                    token_info = await db.get_daily_token_usage(self.member.id)
                    t_used = token_info.get("tokens_used", 0)
                    t_max = token_info.get("max_limit", 500000)
                    t_pct = min(100, int((t_used / t_max) * 100))
                    t_filled = min(10, int(round((t_used / t_max) * 10)))
                    t_bar = f"`[{'█' * t_filled}{'░' * (10 - t_filled)}]` {t_pct}%"
                    t_midnight = int(((datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)).timestamp())
                    token_display_str = (
                        f"• **Used:** `{t_used:,}` / `{t_max:,}` tokens\n"
                        f"• **Quota:** {t_bar}\n"
                        f"• **Resets:** <t:{t_midnight}:R>"
                    )

            self.cached_sections["about_memory"] = {
                "about_me": about_me,
                "token_display_str": token_display_str,
                "user_memory": user_memory if len(user_memory) <= 1024 else user_memory[:1020] + "...",
            }

        elif section == "server_info":
            joined_ts = int(self.member.joined_at.timestamp()) if hasattr(self.member, "joined_at") and self.member.joined_at else 0
            from utils.members import ensure_chunked

            await ensure_chunked(self.guild)
            joined_members = sorted((m for m in self.guild.members if m.joined_at), key=lambda m: m.joined_at)  # cache-ok: after ensure_chunked
            try:
                join_position = str(joined_members.index(self.member) + 1)
            except ValueError:
                join_position = "Unknown"

            boosting_text = (
                f"Yes (since <t:{int(self.member.premium_since.timestamp())}:D>)"
                if getattr(self.member, "premium_since", None)
                else "Not boosting"
            )

            invite_str = "0 net (No invites tracked yet)"
            if db and hasattr(db, "get_user_invites"):
                user_inv = await db.get_user_invites(self.guild.id, self.member.id)
                net_inv = user_inv.get("net", 0)
                reg_inv = user_inv.get("regular", 0)
                left_inv = user_inv.get("leaves", 0)
                fake_inv = user_inv.get("fakes", 0)
                if reg_inv > 0:
                    rank_num, _ = await db.get_user_invite_rank(self.guild.id, self.member.id)
                    rank_tag = f" • Rank #{rank_num}" if rank_num > 0 else ""
                    invite_str = f"**{net_inv:+}** net `({reg_inv} reg, {left_inv} left, {fake_inv} fake)`{rank_tag}"

            member_roles = getattr(self.member, "roles", [])
            roles = sorted((r for r in member_roles if r != self.guild.default_role), key=lambda r: r.position, reverse=True) if member_roles else []
            roles_text = ", ".join(r.mention for r in roles) if roles else "None"
            if len(roles_text) > 1024:
                roles_text = roles_text[:1000] + "… (truncated)"

            perms = getattr(self.member, "guild_permissions", None)
            if perms and perms.administrator:
                perms_text = "Administrator (All server permissions)"
            elif perms:
                granted = [name.replace("_", " ").title() for name, value in perms if value]
                perms_text = ", ".join(granted) if granted else "None"
                if len(perms_text) > 1024:
                    perms_text = perms_text[:1000] + "… (truncated)"
            else:
                perms_text = "None"

            membership_lines = [
                f"• **Join Position:** #{join_position}",
                f"• **Joined Server:** <t:{joined_ts}:D> (<t:{joined_ts}:R>)",
                f"• **Boosting Status:** {boosting_text}",
                f"• **Server Invites:** {invite_str}",
            ]

            self.cached_sections["server_info"] = {
                "membership_lines": membership_lines,
                "roles_text": roles_text,
                "roles_count": len(roles),
                "perms_text": perms_text,
            }

        elif section == "music":
            music_stats = await db.get_user_music_stats(self.member.id) if (db and hasattr(db, "get_user_music_stats")) else {}
            total_plays = music_stats.get("total_plays", 0)
            total_hours = music_stats.get("total_hours", 0.0)
            top_tracks = music_stats.get("top_tracks", [])
            top_friends = music_stats.get("top_friends", [])
            top_servers = music_stats.get("top_servers", [])

            comp_names = {}
            for f in top_friends:
                f_uid = f.get("user_id", f.get("companion_id", 0))
                if f_uid:
                    from utils.members import person_name

                    comp_names[f_uid] = person_name(self.bot, self.guild, f_uid)

            guild_names = {}
            for s in top_servers:
                s_gid = s.get("guild_id", 0)
                if s_gid:
                    g = self.bot.get_guild(s_gid) if hasattr(self.bot, "get_guild") else None
                    guild_names[s_gid] = g.name if g else f"Server {s_gid}"

            summary_lines = [
                f"• **Total Plays:** `{total_plays:,}` tracks",
                f"• **Listening Time:** `{total_hours}` hours",
            ]
            if top_friends:
                friend_str_list = [f"**{comp_names.get(f.get('user_id', f.get('companion_id', 0)), 'User')}** (`{f.get('count', 1)}`x)" for f in top_friends[:3]]
                summary_lines.append(f"• **Listening Buddies:** {', '.join(friend_str_list)}")
            if top_servers:
                server_str_list = [f"**{guild_names.get(s.get('guild_id', 0), 'Server')}** (`{s.get('count', 1)}` plays)" for s in top_servers[:3]]
                summary_lines.append(f"• **Top Servers:** {', '.join(server_str_list)}")

            track_lines = []
            if top_tracks:
                for idx, trk in enumerate(top_tracks[:4], start=1):
                    t_title = trk.get("title", "Unknown Track")
                    t_author = trk.get("author", "Artist")
                    t_plays = trk.get("plays", trk.get("count", 1))
                    track_lines.append(f"`{idx}.` **{t_title}** by *{t_author}* (`{t_plays}` plays)")

            self.cached_sections["music"] = {
                "summary_lines": summary_lines,
                "track_lines": track_lines,
            }

            # Generate aesthetic PIL music card if not a bot
            if not self.member.bot and "music" not in self.cached_images:
                try:
                    music_buf = await asyncio.wait_for(
                        self.image_gen.generate_music_card(
                            self.member,
                            music_stats,
                            companion_names=comp_names,
                            guild_names=guild_names,
                        ),
                        timeout=5.0,
                    )
                    self.cached_images["music"] = music_buf.getvalue()
                except Exception as e:
                    logger.debug(f"Failed to generate music card: {e}")


class Info(commands.Cog):
    """User and server utility info cog."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.image_gen = ImageGenerator()

    @app_commands.command(name="profile", description="View your profile or someone else's.")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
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

        from utils.members import resolve_member

        member = await resolve_member(interaction.guild, target_user.id) or target_user

        try:
            full_user = await self.bot.fetch_user(member.id)
        except discord.HTTPException:
            full_user = member  # type: ignore

        # -------------------------------------------------------------
        # FAST INITIAL LOAD: Fetch only lightweight overview data
        # -------------------------------------------------------------
        db = getattr(self.bot, "db_manager", None)
        about_me = "No 'About Me' set yet. Click 'Edit About Me' below to set one!"
        user_cmd_count = 0

        if db:
            fetched_about = await db.get_user_about_me(member.id)
            if fetched_about:
                about_me = fetched_about
            user_cmd_count = await db.get_user_command_stats(member.id)

        # Status
        status_map = {
            discord.Status.online: "Online",
            discord.Status.idle: "Idle",
            discord.Status.dnd: "Do Not Disturb",
            discord.Status.offline: "Offline / Invisible",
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
            "bug_hunter_level_2": "Bug Hunter Gold",
            "early_supporter": "Early Supporter",
            "verified_bot_developer": "Verified Developer",
            "active_developer": "Active Developer",
            "discord_certified_moderator": "Certified Moderator",
        }
        badges = [flag_labels[flag] for flag, value in member.public_flags if value and flag in flag_labels]
        badges_text = ", ".join(badges) if badges else "None"

        created_ts = int(member.created_at.timestamp()) if hasattr(member, "created_at") else 0

        # Activity
        activity_text = "None"
        activities = getattr(member, "activities", [])
        if activities:
            act = activities[0]
            if isinstance(act, discord.Spotify):
                activity_text = f"Listening to **{act.title}** by {act.artist}"
            elif isinstance(act, discord.Streaming):
                activity_text = f"Streaming **{act.name}**"
            elif isinstance(act, discord.CustomActivity):
                activity_text = str(act.name) if act.name else "Custom Status"
            elif isinstance(act, discord.Game):
                activity_text = f"Playing **{act.name}**"
            elif isinstance(act, discord.Activity):
                activity_text = str(act.name)

        # Quick Activity Rank String
        active_tier_str = "None"
        activity_rank_str = "Unranked"
        if not member.bot:
            from utils.activity_cache import activity_cache
            guild_id = interaction.guild.id
            settings = activity_cache.get_settings(guild_id)
            w_days = settings.get("activity_window_days", 7)
            u_pts = activity_cache.get_user_total_points(guild_id, member.id, w_days)

            role_tiers = sorted(activity_cache.role_tiers.get(guild_id, {}).items(), key=lambda x: x[1])
            for r_id, r_req in role_tiers:
                if u_pts >= r_req:
                    r_obj = interaction.guild.get_role(r_id)
                    if r_obj:
                        active_tier_str = f"{r_obj.mention}"

            lb_data = activity_cache.get_guild_leaderboard(guild_id, w_days)
            for r_idx, (uid, _, _) in enumerate(lb_data, start=1):
                if uid == member.id:
                    activity_rank_str = f"#{r_idx} of {len(lb_data)}"
                    break

        identity_lines = [
            f"• **User:** {member.mention} `({member.id})`",
            f"• **Account Created:** <t:{created_ts}:D> (<t:{created_ts}:R>)",
            f"• **Status:** {status_text}",
            f"• **Badges:** {badges_text}",
        ]

        activity_lines = []
        if not member.bot:
            activity_lines.extend([
                f"• **Activity Rank:** {activity_rank_str} • Tier: {active_tier_str}",
                f"• **Commands Executed:** `{user_cmd_count:,}` commands",
            ])
            if activity_text != "None":
                activity_lines.append(f"• **Current Activity:** {activity_text}")

        about_snippet = about_me if len(about_me) <= 250 else about_me[:247] + "..."

        overview_data = {
            "identity_lines": identity_lines,
            "activity_lines": activity_lines,
            "about_snippet": about_snippet,
        }

        view = ProfileView(
            author_id=interaction.user.id,
            member=member,
            guild=interaction.guild,
            full_user=full_user,
            bot=self.bot,
            image_gen=self.image_gen,
            overview_data=overview_data,
        )

        sent = await interaction.followup.send(view=view)
        view.message = sent


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Info(bot))
