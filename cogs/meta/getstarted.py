import asyncio
from typing import Optional, Dict, Any, List
import discord
from discord import app_commands
from discord.ext import commands
from config import config
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    COLOR_PREMIUM,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
    create_v2_card_view,
)


class GetStartedLayoutView(ModernV2LayoutView):
    """Components V2 interactive Launchpad, live server audit, and member quickstart tour."""

    def __init__(
        self,
        author_id: int,
        guild: Optional[discord.Guild],
        configs: Dict[str, Any],
        initial_mode: str = "admin",
    ) -> None:
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild = guild
        self.configs = configs
        self.mode = initial_mode  # "admin", "member", or "guides"
        self._build_layout()

    def _build_layout(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_DEFAULT)

        # -----------------------------------------------------------------
        # MODE 1: Server Setup Launchpad & Live Readiness Audit
        # -----------------------------------------------------------------
        if self.mode == "admin" and self.guild:
            container.add_item(discord.ui.TextDisplay("### 🚀 Dexel Server Setup Launchpad"))
            container.add_item(discord.ui.TextDisplay("*Live readiness audit & 5-minute setup checklist for your server.*"))
            container.add_item(discord.ui.Separator(visible=True))

            # Build Live Readiness Status Checklist
            autolog_cfg = self.configs.get("autolog", {})
            greetings_cfg = self.configs.get("greetings", {})
            activity_roles = self.configs.get("activity_roles", [])
            starboard_cfg = self.configs.get("starboard", {})
            ai_cfg = self.configs.get("ai", {})
            ticket_cfg = self.configs.get("tickets", {})
            feeds = self.configs.get("feeds", [])

            # Status Lines
            status_lines = []

            # 1. AutoLog
            if autolog_cfg.get("enabled") and autolog_cfg.get("log_channel_id"):
                c_id = autolog_cfg["log_channel_id"]
                status_lines.append(f"{EMOJI_REPLYCONT} 🛡️ **AutoLog Audit Channel:** 🟢 Active (<#{c_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 🛡️ **AutoLog Audit Channel:** ⚪ Not Configured (`/autolog`)")

            # 2. Greetings
            if greetings_cfg.get("join_channel_id"):
                c_id = greetings_cfg["join_channel_id"]
                status_lines.append(f"{EMOJI_REPLYCONT} 👋 **Welcome Banners:** 🟢 Active (<#{c_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 👋 **Welcome Banners:** ⚪ Not Configured (`/greeting`)")

            # 3. Activity Roles
            if activity_roles:
                status_lines.append(f"{EMOJI_REPLYCONT} 📈 **Activity Role Tiers:** 🟢 Active ({len(activity_roles)} tiers configured)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 📈 **Activity Role Tiers:** ⚪ Default (0 tiers) (`/activity config`)")

            # 4. Starboard
            if starboard_cfg.get("enabled") and starboard_cfg.get("channel_id"):
                c_id = starboard_cfg["channel_id"]
                status_lines.append(f"{EMOJI_REPLYCONT} ⭐ **Community Starboard:** 🟢 Active (<#{c_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} ⭐ **Community Starboard:** ⚪ Not Configured (`/starboard config`)")

            # 5. AI Assistant
            ai_channel_id = ai_cfg.get("channel_id")
            if ai_channel_id:
                status_lines.append(f"{EMOJI_REPLYCONT} 🤖 **AI Response Channels:** 🟢 Active (<#{ai_channel_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 🤖 **AI Response Channels:** ⚪ None designated (`/ai config`)")

            # 6. Support Tickets
            if ticket_cfg and ticket_cfg.get("panel_channel_id"):
                c_id = ticket_cfg["panel_channel_id"]
                status_lines.append(f"{EMOJI_REPLYCONT} 🎟️ **Support Ticket Panel:** 🟢 Deployed (<#{c_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 🎟️ **Support Ticket Panel:** ⚪ Not Deployed (`/ticket config`)")

            # 7. Feeds
            if feeds:
                status_lines.append(f"{EMOJI_REPLYCONT} 📰 **Content Subscriptions:** 🟢 Active ({len(feeds)} subscriptions)")
            else:
                status_lines.append(f"{EMOJI_REPLYCONT} 📰 **Content Subscriptions:** ⚪ 0 Subscriptions (`/feed config`)")

            # 8. Counting
            counting_cfg = self.configs.get("counting", {})
            if counting_cfg.get("channel_id"):
                c_id = counting_cfg["channel_id"]
                status_lines.append(f"{EMOJI_REPLY} 🔢 **Counting Channel:** 🟢 Active (<#{c_id}>)")
            else:
                status_lines.append(f"{EMOJI_REPLY} 🔢 **Counting Channel:** ⚪ Not Configured (`/counting setup`)")

            container.add_item(discord.ui.TextDisplay("**Live Module Status**\n" + "\n".join(status_lines)))
            container.add_item(discord.ui.Separator(visible=True))

            # 5-Minute Setup Steps
            workflow_text = (
                "**Recommended 5-Minute Setup Steps**\n"
                f"{EMOJI_REPLYCONT} **1. Security:** Run `/autolog` to set your log channel & `/dehoist` to clean usernames.\n"
                f"{EMOJI_REPLYCONT} **2. Welcome:** Run `/greeting` to enable banner graphics & automatic join roles.\n"
                f"{EMOJI_REPLYCONT} **3. Engagement:** Run `/activity config` for level roles & `/starboard config` for highlights.\n"
                f"{EMOJI_REPLYCONT} **4. Interactive:** Run `/counting setup` for counting channel & `/ticket config` for support tickets.\n"
                f"{EMOJI_REPLY} **5. AI & Feeds:** Run `/ai config` for AI channels & `/feed config` for subscriptions."
            )
            container.add_item(discord.ui.TextDisplay(workflow_text))
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# Dexel Launchpad • Run /help to explore all commands."))

            # Mode switch buttons
            nav_row = discord.ui.ActionRow()
            admin_btn = discord.ui.Button(label="Server Checklist", style=discord.ButtonStyle.primary, emoji="🛡️")
            admin_btn.disabled = True
            nav_row.add_item(admin_btn)

            member_btn = discord.ui.Button(label="Member Tour", style=discord.ButtonStyle.secondary, emoji="👤")
            member_btn.callback = self._make_mode_callback("member")
            nav_row.add_item(member_btn)

            guides_btn = discord.ui.Button(label="Setup Guides", style=discord.ButtonStyle.secondary, emoji="📖")
            guides_btn.callback = self._make_mode_callback("guides")
            nav_row.add_item(guides_btn)
            container.add_item(nav_row)

            # Link Buttons
            link_row = discord.ui.ActionRow()
            if hasattr(config, "DOCS_URL") and config.DOCS_URL:
                link_row.add_item(discord.ui.Button(label="Docs", emoji="📚", style=discord.ButtonStyle.link, url=config.DOCS_URL))
            if config.GUILD_INVITE_LINK:
                link_row.add_item(discord.ui.Button(label="Support Server", emoji="💬", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
            if link_row.children:
                container.add_item(link_row)

            self.add_item(container)
            return

        # -----------------------------------------------------------------
        # MODE 2: Setup Guides Quick Links
        # -----------------------------------------------------------------
        if self.mode == "guides":
            container.add_item(discord.ui.TextDisplay("### 📖 Dexel Setup & Workflow Guides"))
            container.add_item(discord.ui.TextDisplay("*Interactive walkthroughs for configuring core Dexel modules.*"))
            container.add_item(discord.ui.Separator(visible=True))

            guides_overview = (
                "**Available In-Depth Guides (Available in `/help`)**\n"
                f"{EMOJI_REPLYCONT} 🚀 **5-Minute Server Setup** — Security, welcomer, leveling & AI channels\n"
                f"{EMOJI_REPLYCONT} 📈 **Activity & Level Roles** — Dynamic text/voice XP & automated role tiers\n"
                f"{EMOJI_REPLYCONT} 🎵 **Music & Audio Setup** — High quality music playback with Lavalink v4\n"
                f"{EMOJI_REPLYCONT} 🤖 **AI Assistant & BYOK** — Dedicated response channels & custom API keys\n"
                f"{EMOJI_REPLYCONT} 🎁 **Split or Steal Giveaways** — Game theory, Odds Passports & multipliers\n"
                f"{EMOJI_REPLYCONT} ⭐ **Starboard & Highlights** — Community reaction feeds & leaderboards\n"
                f"{EMOJI_REPLY} 🛡️ **Security & Moderation** — AutoLog audit center & safe dehoisting"
            )
            container.add_item(discord.ui.TextDisplay(guides_overview))
            container.add_item(discord.ui.Separator(visible=True))
            container.add_item(discord.ui.TextDisplay("-# Run /help and select the 'Guides' tab for full step-by-step articles."))

            nav_row = discord.ui.ActionRow()
            if self.guild:
                admin_btn = discord.ui.Button(label="Server Checklist", style=discord.ButtonStyle.secondary, emoji="🛡️")
                admin_btn.callback = self._make_mode_callback("admin")
                nav_row.add_item(admin_btn)

            member_btn = discord.ui.Button(label="Member Tour", style=discord.ButtonStyle.secondary, emoji="👤")
            member_btn.callback = self._make_mode_callback("member")
            nav_row.add_item(member_btn)

            guides_btn = discord.ui.Button(label="Setup Guides", style=discord.ButtonStyle.primary, emoji="📖")
            guides_btn.disabled = True
            nav_row.add_item(guides_btn)
            container.add_item(nav_row)

            link_row = discord.ui.ActionRow()
            if hasattr(config, "DOCS_URL") and config.DOCS_URL:
                link_row.add_item(discord.ui.Button(label="Documentation", emoji="📚", style=discord.ButtonStyle.link, url=config.DOCS_URL))
            if config.GUILD_INVITE_LINK:
                link_row.add_item(discord.ui.Button(label="Support Server", emoji="💬", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
            if link_row.children:
                container.add_item(link_row)

            self.add_item(container)
            return

        # -----------------------------------------------------------------
        # MODE 3: Member Quickstart Tour
        # -----------------------------------------------------------------
        container.add_item(discord.ui.TextDisplay("### 🌟 Welcome to Dexel — Member Quickstart"))
        container.add_item(discord.ui.TextDisplay("*Your all-in-one companion for AI, music, gaming, and community engagement.*"))
        container.add_item(discord.ui.Separator(visible=True))

        member_tour = (
            "**Feature Highlights for Server Members**\n\n"
            f"{EMOJI_REPLYCONT} 🎵 **Music & Audio Streaming (`/play`, `/queue`, `/nowplaying`)**\n"
            f"Stream music with Lavalink v4. Search songs, manage queues, loop, shuffle, and control playback with interactive player controls.\n\n"
            f"{EMOJI_REPLYCONT} 🤖 **Dexel AI Studio (`/ai chat`, `/imagine`, `/transcribe`)**\n"
            f"Chat with Dexel AI for web research and coding assistance. Generate artwork with `/imagine`, transcribe voice notes with `/transcribe`, or explore research papers with `/paper`.\n\n"
            f"{EMOJI_REPLYCONT} 🎮 **Interactive Games & Fun (`/counting`, `/afk`)**\n"
            f"Engage in server counting with math expression support and personal records, or set smart AFK statuses across server or global scopes with inbox delivery.\n\n"
            f"{EMOJI_REPLYCONT} 🏆 **Activity & Starboard (`/profile`, `/activity leaderboard`)**\n"
            f"Chat in text and voice channels to climb the activity leaderboard and earn automated role tiers. Customize your bio in `/profile` and star great messages for `/starboard`.\n\n"
            f"{EMOJI_REPLY} ⏰ **Personal Productivity (`/remind create`, `/settings`, `/translate`)**\n"
            f"Set localized reminders with natural language, translate messages across languages, and manage personal preferences in `/settings`."
        )
        container.add_item(discord.ui.TextDisplay(member_tour))
        container.add_item(discord.ui.Separator(visible=True))
        container.add_item(discord.ui.TextDisplay("-# Dexel Quickstart • Run /help to view all available commands."))

        nav_row = discord.ui.ActionRow()
        if self.guild:
            admin_btn = discord.ui.Button(label="Server Checklist", style=discord.ButtonStyle.secondary, emoji="🛡️")
            admin_btn.callback = self._make_mode_callback("admin")
            nav_row.add_item(admin_btn)

        member_btn = discord.ui.Button(label="Member Tour", style=discord.ButtonStyle.primary, emoji="👤")
        member_btn.disabled = True
        nav_row.add_item(member_btn)

        guides_btn = discord.ui.Button(label="Setup Guides", style=discord.ButtonStyle.secondary, emoji="📖")
        guides_btn.callback = self._make_mode_callback("guides")
        nav_row.add_item(guides_btn)
        container.add_item(nav_row)

        link_row = discord.ui.ActionRow()
        if hasattr(config, "DOCS_URL") and config.DOCS_URL:
            link_row.add_item(discord.ui.Button(label="Documentation", emoji="📚", style=discord.ButtonStyle.link, url=config.DOCS_URL))
        if config.GUILD_INVITE_LINK:
            link_row.add_item(discord.ui.Button(label="Support Server", emoji="💬", style=discord.ButtonStyle.link, url=config.GUILD_INVITE_LINK))
        if link_row.children:
            container.add_item(link_row)

        self.add_item(container)

    def _make_mode_callback(self, target_mode: str):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.author_id:
                await interaction.response.send_message("This interactive menu is not for you.", ephemeral=True)
                return
            self.mode = target_mode
            self._build_layout()
            await interaction.response.edit_message(view=self)
        return callback


class GetStarted(commands.Cog):
    """Dexel Setup Launchpad and Onboarding Assistant."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _get_db(self) -> Any:
        db = getattr(self.bot, "db_manager", None)
        if not db and hasattr(self.bot, "get_db"):
            db = self.bot.get_db()
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    @app_commands.command(
        name="getstarted",
        description="Interactive setup launchpad, live server audit, and quickstart tour.",
    )
    @command_cooldown(1, 3.0)
    async def getstarted_command(self, interaction: discord.Interaction) -> None:
        """Launch the Dexel Setup Launchpad and Readiness Checklist."""
        from utils.decorators import should_be_ephemeral
        await interaction.response.defer(ephemeral=should_be_ephemeral(interaction))

        guild = interaction.guild
        configs: Dict[str, Any] = {}
        initial_mode = "member"

        if guild:
            # Check permissions
            user_perms = getattr(interaction.user, "guild_permissions", None)
            is_admin = bool(
                user_perms and (user_perms.manage_guild or user_perms.administrator)
            )
            initial_mode = "admin" if is_admin else "member"

            # Inspect database configuration for this server in parallel
            db = await self._get_db()
            if db:
                async def _safe_fetch(coro, fallback):
                    try:
                        return await coro
                    except Exception:
                        return fallback

                results = await asyncio.gather(
                    _safe_fetch(db.get_autolog_config(guild.id), {}),
                    _safe_fetch(db.get_greetings_config(guild.id), {}),
                    _safe_fetch(db.get_guild_activity_role_tiers(guild.id), []),
                    _safe_fetch(db.get_starboard_config(guild.id), {}),
                    _safe_fetch(db.get_ai_config(guild.id), {}),
                    _safe_fetch(db.get_ticket_config(guild.id), {}),
                    _safe_fetch(db.get_guild_feed_subscriptions(guild.id), []),
                    _safe_fetch(db.get_counting_config(guild.id), {}),
                )
                configs["autolog"] = results[0]
                configs["greetings"] = results[1]
                configs["activity_roles"] = results[2]
                configs["starboard"] = results[3]
                configs["ai"] = results[4]
                configs["tickets"] = results[5]
                configs["feeds"] = results[6]
                configs["counting"] = results[7]

        view = GetStartedLayoutView(
            author_id=interaction.user.id,
            guild=guild,
            configs=configs,
            initial_mode=initial_mode,
        )
        await interaction.followup.send(view=view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GetStarted(bot))
