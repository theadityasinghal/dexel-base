import asyncio
import html
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord.ext import commands

from config import config
import hyperparams
from utils.feeds_service import (
    COLOR_GITHUB,
    COLOR_REDDIT,
    COLOR_YOUTUBE,
    GitHubFeedItem,
    GitHubFeedService,
    RedditFeedService,
    YouTubeFeedService,
)
from utils.ui import (
    COLOR_DEFAULT,
    COLOR_PREMIUM,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    ModernV2LayoutView,
)

COLOR_BLACK = discord.Color(0x24292E)


class BaseFeedView(ModernV2LayoutView):
    """Base Components V2 View with database access and author permission checks."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, timeout: float = 900.0):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.author_id = author_id
        self.guild = guild

    async def get_db(self) -> Any:
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            from utils.db import DatabaseManager
            db = DatabaseManager(self.bot.supabase_db)
        return db

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Only the admin configuring feeds can use these controls.", ephemeral=True)
            return False
        return True

    async def update_view(self, interaction: discord.Interaction) -> None:
        if hasattr(self, "build_components"):
            self.build_components()
        if interaction.response.is_done():
            if getattr(interaction, "message", None):
                await interaction.message.edit(view=self)
            else:
                await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)


# =====================================================================
# 1. MAIN FEEDS DASHBOARD VIEW (COMPONENTS V2)
# =====================================================================

class FeedMainDashboardView(BaseFeedView):
    """Components V2 Hub displaying all configured feeds, quota, and actions."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, feeds: List[Any], is_premium: bool = False):
        super().__init__(bot, author_id, guild)
        self.feeds = list(feeds)
        self.is_premium = is_premium
        self.build_components()

    def _format_source_display(self, f: Any) -> str:
        """Returns hyperlinked platform title for a feed subscription."""
        ftype = f.get("feed_type", "reddit")
        source_id = f.get("source_id", "")

        if ftype == "youtube":
            cached_title = YouTubeFeedService.get_cached_title(source_id)
            display_title = cached_title if cached_title else source_id
            return f"YouTube: [{display_title}](https://youtube.com/channel/{source_id})"
        elif ftype in ("github", "github_repo"):
            if ":" in source_id:
                repo, subtype = source_id.split(":", 1)
            else:
                repo, subtype = source_id, "releases"
            return f"GitHub: [{repo}](https://github.com/{repo}) ({subtype})"
        elif ftype == "github_user":
            clean_user = source_id.removeprefix("@")
            return f"GitHub User: [@{clean_user}](https://github.com/{clean_user})"
        else:
            clean_sub = source_id.removeprefix("r/").removeprefix("/")
            return f"Reddit: [r/{clean_sub}](https://reddit.com/r/{clean_sub})"

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_BLACK)

        max_feeds = hyperparams.FEEDS_MAX_PER_GUILD
        current_count = len(self.feeds)

        # Header Section
        header_text = f"### Feeds Control Hub — {self.guild.name}\n*Automated content delivery for Reddit, YouTube & GitHub*"
        if self.guild.icon and hasattr(discord.ui, "Thumbnail") and hasattr(discord.ui, "Section"):
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(header_text),
                    accessory=discord.ui.Thumbnail(self.guild.icon.url),
                )
            )
        else:
            container.add_item(discord.ui.TextDisplay(header_text))

        container.add_item(discord.ui.Separator(visible=True))

        # Quota and usage
        total_delivered = sum(f.get("total_posts_delivered", 0) for f in self.feeds)
        usage_line = (
            f"**Quota & Statistics**\n"
            f"{EMOJI_REPLYCONT} **Active Feeds**: `{current_count}/{max_feeds}`\n"
            f"{EMOJI_REPLY} **Delivered**: `{total_delivered:,}` total posts dispatched\n"
        )

        # Subscriptions list (safely truncated to fit Discord 4000 char limits)
        feed_lines = []
        if self.feeds:
            display_limit = 20
            for f in self.feeds[:display_limit]:
                status_icon = "[Active]" if f["enabled"] else "[Paused]"
                if f.get("last_error"):
                    status_icon = "[Error]"

                sub_display = self._format_source_display(f)
                ch_mention = f"<#{f['channel_id']}>"
                role_info = f" • Ping: <@&{f['ping_role_id']}>" if f.get("ping_role_id") else ""
                wh_tag = " `[Webhook]`" if f.get("use_webhook") else ""
                err_info = f" `[{f['last_error']}]`" if f.get("last_error") else ""

                feed_lines.append(f"`{status_icon}` {sub_display} → {ch_mention}{role_info}{wh_tag}{err_info}")

            if len(self.feeds) > display_limit:
                feed_lines.append(f"*... and {len(self.feeds) - display_limit} more configured feeds*")
        else:
            feed_lines.append("*No feeds configured yet. Click **Add Feed** below to get started.*")

        feed_tree = "\n".join([f"{EMOJI_REPLY if i == len(feed_lines)-1 else EMOJI_REPLYCONT} {line}" for i, line in enumerate(feed_lines)])
        overview_text = f"{usage_line}\n**Active Subscriptions**\n{feed_tree}"
        container.add_item(discord.ui.TextDisplay(overview_text[:4000]))

        container.add_item(discord.ui.Separator(visible=True))

        # Select menu for existing feeds
        if self.feeds:
            select_options = []
            for f in self.feeds[:25]:
                ftype = f.get("feed_type", "reddit")
                source_id = f.get("source_id", "")

                if ftype == "youtube":
                    cached_title = YouTubeFeedService.get_cached_title(source_id)
                    label = f"YouTube: {cached_title or source_id}"
                elif ftype in ("github", "github_repo"):
                    label = f"GitHub: {source_id}"
                elif ftype == "github_user":
                    label = f"GitHub User: @{source_id}"
                else:
                    label = f"Reddit: r/{source_id}"

                ch = self.guild.get_channel(f["channel_id"])
                desc = f"Channel: #{ch.name if ch else f['channel_id']}"
                if f.get("last_error"):
                    desc = f"Error: {f['last_error']}"
                elif not f["enabled"]:
                    desc += " (Paused)"

                select_options.append(
                    discord.SelectOption(
                        label=label[:100],
                        value=str(f["id"]),
                        description=desc[:100],
                    )
                )

            select_row = discord.ui.ActionRow()
            select = discord.ui.Select(placeholder="Select a feed to inspect or manage...", options=select_options)
            select.callback = self._on_select_feed
            select_row.add_item(select)
            container.add_item(select_row)

        # Action Buttons
        btn_row = discord.ui.ActionRow()
        add_btn = discord.ui.Button(
            label="Add Feed",
            style=discord.ButtonStyle.primary,
            disabled=(current_count >= max_feeds),
        )
        add_btn.callback = self._on_add_feed
        btn_row.add_item(add_btn)

        refresh_btn = discord.ui.Button(label="Refresh", style=discord.ButtonStyle.secondary)
        refresh_btn.callback = self._on_refresh
        btn_row.add_item(refresh_btn)

        container.add_item(btn_row)
        self.add_item(container)

    async def _on_select_feed(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if not interaction.data.get("values"):
            return
        feed_id = int(interaction.data["values"][0])
        db = await self.get_db()
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        feed = await db.get_feed_subscription(feed_id)
        if not feed:
            await interaction.followup.send("Feed not found.", ephemeral=True)
            return

        detail_view = FeedDetailManageView(self.bot, self.author_id, self.guild, feed, self.is_premium)
        await interaction.edit_original_response(view=detail_view)

    async def _on_add_feed(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        add_view = FeedAddPlatformSelectView(self.bot, self.author_id, self.guild, self.is_premium)
        await interaction.edit_original_response(view=add_view)

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        if db:
            self.feeds = await db.get_guild_feed_subscriptions(self.guild.id)
        self.build_components()
        await interaction.edit_original_response(view=self)


# =====================================================================
# 2. ADD FEED WORKFLOW (COMPONENTS V2)
# =====================================================================

class FeedAddPlatformSelectView(BaseFeedView):
    """Step 1: Choose Platform (Components V2)."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, is_premium: bool = False):
        super().__init__(bot, author_id, guild)
        self.is_premium = is_premium
        self.build_components()

    def build_components(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=COLOR_BLACK)

        container.add_item(discord.ui.TextDisplay("### Add New Content Feed\n*Choose a platform to connect to your server*"))
        container.add_item(discord.ui.Separator(visible=True))

        platforms_text = (
            f"**Supported Integrations**\n"
            f"{EMOJI_REPLYCONT} **Reddit**: Submissions from any subreddit with image & video previews.\n"
            f"{EMOJI_REPLYCONT} **YouTube**: Video uploads from any channel handle, URL, or ID.\n"
            f"{EMOJI_REPLYCONT} **GitHub Repo**: Releases, Commits, Tags, or Wiki edits from any repository.\n"
            f"{EMOJI_REPLY} **GitHub User**: Public activity stream (starred, new repos, forks, PRs/issues)."
        )
        container.add_item(discord.ui.TextDisplay(platforms_text))
        container.add_item(discord.ui.Separator(visible=True))

        row = discord.ui.ActionRow()
        reddit_btn = discord.ui.Button(label="Reddit Feed", style=discord.ButtonStyle.primary)
        reddit_btn.callback = self._on_select_reddit
        row.add_item(reddit_btn)

        yt_btn = discord.ui.Button(label="YouTube Feed", style=discord.ButtonStyle.primary)
        yt_btn.callback = self._on_select_youtube
        row.add_item(yt_btn)

        gh_repo_btn = discord.ui.Button(label="GitHub Repo", style=discord.ButtonStyle.primary)
        gh_repo_btn.callback = self._on_select_github_repo
        row.add_item(gh_repo_btn)

        gh_user_btn = discord.ui.Button(label="GitHub User", style=discord.ButtonStyle.primary)
        gh_user_btn.callback = self._on_select_github_user
        row.add_item(gh_user_btn)

        container.add_item(row)

        row2 = discord.ui.ActionRow()
        back_btn = discord.ui.Button(label="Back to Hub", style=discord.ButtonStyle.secondary)
        back_btn.callback = self._on_back
        row2.add_item(back_btn)

        container.add_item(row2)
        self.add_item(container)

    async def _on_select_reddit(self, interaction: discord.Interaction) -> None:
        modal = FeedInitialConfigModal(self.bot, self.author_id, self.guild, self.is_premium)
        await interaction.response.send_modal(modal)

    async def _on_select_youtube(self, interaction: discord.Interaction) -> None:
        modal = FeedAddYouTubeModal(self.bot, self.author_id, self.guild, self.is_premium)
        await interaction.response.send_modal(modal)

    async def _on_select_github_repo(self, interaction: discord.Interaction) -> None:
        modal = FeedAddGitHubRepoModal(self.bot, self.author_id, self.guild, self.is_premium)
        await interaction.response.send_modal(modal)

    async def _on_select_github_user(self, interaction: discord.Interaction) -> None:
        modal = FeedAddGitHubUserModal(self.bot, self.author_id, self.guild, self.is_premium)
        await interaction.response.send_modal(modal)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        feeds = await db.get_guild_feed_subscriptions(self.guild.id) if db else []
        hub_view = FeedMainDashboardView(self.bot, self.author_id, self.guild, feeds, self.is_premium)
        await interaction.edit_original_response(view=hub_view)


class FeedInitialConfigModal(discord.ui.Modal, title="Configure Reddit Feed"):
    subreddit_input = discord.ui.TextInput(
        label="Subreddit Name",
        placeholder="e.g. gaming, memes, or technology",
        max_length=32,
        required=True,
    )
    flair_input = discord.ui.TextInput(
        label="Flair / Tag Filter (Optional)",
        placeholder="e.g. News, Patch Notes (comma-separated)",
        max_length=100,
        required=False,
    )
    message_input = discord.ui.TextInput(
        label="Custom Message Template (Optional)",
        placeholder="{role} New post in {subreddit}: {title}\n{url}",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, is_premium: bool = False):
        super().__init__()
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.is_premium = is_premium

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        sub_raw = self.subreddit_input.value.strip()
        flair_raw = self.flair_input.value.strip() or None
        msg_raw = self.message_input.value.strip() or None

        is_valid, msg, meta = await RedditFeedService.validate_subreddit(sub_raw)
        if not is_valid:
            await interaction.followup.send(f"Error: {msg}", ephemeral=True)
            return

        clean_sub = RedditFeedService.clean_subreddit_name(sub_raw)

        picker_view = FeedChannelPickerView(
            bot=self.bot,
            author_id=self.author_id,
            guild=self.guild,
            feed_type="reddit",
            source_id=clean_sub,
            source_title=f"r/{clean_sub}",
            source_url=f"https://reddit.com/r/{clean_sub}",
            flair_filter=flair_raw,
            custom_message=msg_raw,
            is_premium=self.is_premium,
        )
        await interaction.edit_original_response(view=picker_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.feeds").error(f"Error in FeedInitialConfigModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while validating this Reddit feed. Please check the subreddit name and try again."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


class FeedAddYouTubeModal(discord.ui.Modal, title="Configure YouTube Feed"):
    channel_input = discord.ui.TextInput(
        label="YouTube Channel Handle / URL / ID",
        placeholder="e.g. @MrBeast, @mkbhd, or UC...",
        max_length=120,
        required=True,
    )
    message_input = discord.ui.TextInput(
        label="Custom Announcement Template (Optional)",
        placeholder="{role} {channel} uploaded a new video! {title}\n{url}",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, is_premium: bool = False):
        super().__init__()
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.is_premium = is_premium

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        query = self.channel_input.value.strip()
        msg_raw = self.message_input.value.strip() or None

        success, msg, channel_id, channel_title = await YouTubeFeedService.resolve_channel(query)
        if not success or not channel_id:
            await interaction.followup.send(f"Error: {msg}", ephemeral=True)
            return

        picker_view = FeedChannelPickerView(
            bot=self.bot,
            author_id=self.author_id,
            guild=self.guild,
            feed_type="youtube",
            source_id=channel_id,
            source_title=channel_title or channel_id,
            source_url=f"https://youtube.com/channel/{channel_id}",
            flair_filter=None,
            custom_message=msg_raw,
            is_premium=self.is_premium,
        )
        await interaction.edit_original_response(view=picker_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.feeds").error(f"Error in FeedAddYouTubeModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while resolving this YouTube channel. Please check the channel handle and try again."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


class FeedAddGitHubRepoModal(discord.ui.Modal, title="Configure GitHub Repo Feed"):
    repo_input = discord.ui.TextInput(
        label="Repository (owner/repo or URL)",
        placeholder="e.g. discordpy/discord.py or vercel/next.js",
        max_length=100,
        required=True,
    )
    subtype_input = discord.ui.TextInput(
        label="Feed Type (releases, commits, tags, wiki)",
        placeholder="releases (default), commits, tags, or wiki",
        default="releases",
        max_length=20,
        required=True,
    )
    filter_input = discord.ui.TextInput(
        label="Keyword / Tag Filter (Optional)",
        placeholder="e.g. patch, v2, update (comma-separated)",
        max_length=100,
        required=False,
    )
    message_input = discord.ui.TextInput(
        label="Custom Announcement Template (Optional)",
        placeholder="{role} New {event} in {repo}: {title}\n{url}",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, is_premium: bool = False):
        super().__init__()
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.is_premium = is_premium

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        repo_raw = self.repo_input.value.strip()
        subtype_raw = self.subtype_input.value.strip().lower() or "releases"
        if subtype_raw not in ("releases", "commits", "tags", "wiki"):
            subtype_raw = "releases"

        filter_raw = self.filter_input.value.strip() or None
        msg_raw = self.message_input.value.strip() or None

        owner, repo = GitHubFeedService.clean_repo_name(repo_raw)
        if not owner or not repo:
            await interaction.followup.send("Error: Please provide a valid repository in the format `owner/repo` or full GitHub URL.", ephemeral=True)
            return

        is_valid, msg, meta = await GitHubFeedService.validate_repo(owner, repo, subtype=subtype_raw)
        if not is_valid:
            await interaction.followup.send(f"Error: {msg}", ephemeral=True)
            return

        source_key = f"{owner}/{repo}:{subtype_raw}"
        picker_view = FeedChannelPickerView(
            bot=self.bot,
            author_id=self.author_id,
            guild=self.guild,
            feed_type="github_repo",
            source_id=source_key,
            source_title=f"{owner}/{repo} ({subtype_raw})",
            source_url=f"https://github.com/{owner}/{repo}",
            flair_filter=filter_raw,
            custom_message=msg_raw,
            is_premium=self.is_premium,
        )
        await interaction.edit_original_response(view=picker_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.feeds").error(f"Error in FeedAddGitHubRepoModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while validating this GitHub repository. Please verify the repository path and try again."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


class FeedAddGitHubUserModal(discord.ui.Modal, title="Configure GitHub User Feed"):
    user_input = discord.ui.TextInput(
        label="GitHub Username or Profile URL",
        placeholder="e.g. torvalds or @shadcn",
        max_length=60,
        required=True,
    )
    message_input = discord.ui.TextInput(
        label="Custom Announcement Template (Optional)",
        placeholder="{role} @{author} did {title}\n{url}",
        style=discord.TextStyle.paragraph,
        max_length=500,
        required=False,
    )

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, is_premium: bool = False):
        super().__init__()
        self.bot = bot
        self.author_id = author_id
        self.guild = guild
        self.is_premium = is_premium

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        user_raw = self.user_input.value.strip()
        msg_raw = self.message_input.value.strip() or None

        clean_user = GitHubFeedService.clean_username(user_raw)
        if not clean_user:
            await interaction.followup.send("Error: Please provide a valid GitHub username.", ephemeral=True)
            return

        is_valid, msg, meta = await GitHubFeedService.validate_user(clean_user)
        if not is_valid:
            await interaction.followup.send(f"Error: {msg}", ephemeral=True)
            return

        picker_view = FeedChannelPickerView(
            bot=self.bot,
            author_id=self.author_id,
            guild=self.guild,
            feed_type="github_user",
            source_id=clean_user,
            source_title=f"@{clean_user}",
            source_url=f"https://github.com/{clean_user}",
            flair_filter=None,
            custom_message=msg_raw,
            is_premium=self.is_premium,
        )
        await interaction.edit_original_response(view=picker_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.feeds").error(f"Error in FeedAddGitHubUserModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while validating this GitHub user profile. Please verify the username and try again."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


class FeedChannelPickerView(BaseFeedView):
    """Step 2: Choose Destination Channel and Optional Ping Role (Components V2)."""

    def __init__(
        self,
        bot: commands.Bot,
        author_id: int,
        guild: discord.Guild,
        feed_type: str = "reddit",
        source_id: str = "",
        source_title: str = "",
        source_url: str = "",
        flair_filter: Optional[str] = None,
        custom_message: Optional[str] = None,
        is_premium: bool = False,
    ):
        super().__init__(bot, author_id, guild)
        self.feed_type = feed_type
        self.source_id = source_id
        self.source_title = source_title or source_id
        self.source_url = source_url or ""
        self.flair_filter = flair_filter
        self.custom_message = custom_message
        self.is_premium = is_premium
        self.selected_channel_id: Optional[int] = None
        self.selected_role_id: Optional[int] = None
        self.build_components()

    def build_components(self) -> None:
        self.clear_items()

        # Match container accent color to platform
        if self.feed_type == "reddit":
            accent = COLOR_REDDIT
            header_title = f"Set Target for [{self.source_title}]({self.source_url})"
            source_line = f"{EMOJI_REPLYCONT} **Subreddit**: [{self.source_title}]({self.source_url})\n"
        elif self.feed_type == "youtube":
            accent = COLOR_YOUTUBE
            header_title = f"Set Target for [{self.source_title}]({self.source_url})"
            source_line = f"{EMOJI_REPLYCONT} **YouTube Channel**: [{self.source_title}]({self.source_url})\n"
        elif self.feed_type in ("github", "github_repo"):
            accent = COLOR_GITHUB
            header_title = f"Set Target for [{self.source_title}]({self.source_url})"
            source_line = f"{EMOJI_REPLYCONT} **GitHub Repo**: [{self.source_title}]({self.source_url})\n"
        else:
            accent = COLOR_GITHUB
            header_title = f"Set Target for [{self.source_title}]({self.source_url})"
            source_line = f"{EMOJI_REPLYCONT} **GitHub User**: [{self.source_title}]({self.source_url})\n"

        container = discord.ui.Container(accent_color=accent)
        container.add_item(discord.ui.TextDisplay(f"### {header_title}\n*Choose where updates will be delivered*"))
        container.add_item(discord.ui.Separator(visible=True))

        ch_text = f"<#{self.selected_channel_id}>" if self.selected_channel_id else "*Not selected (required)*"
        role_text = f"<@&{self.selected_role_id}>" if self.selected_role_id else "*None (optional)*"

        details_parts = [
            f"**Configuration Details**\n",
            source_line,
            f"{EMOJI_REPLYCONT} **Destination Channel**: {ch_text}\n",
            f"{EMOJI_REPLY} **Ping Role**: {role_text}",
        ]
        if self.flair_filter:
            details_parts.append(f"\n{EMOJI_REPLY} **Filter**: `{self.flair_filter}`")

        details_text = "".join(details_parts)
        if self.custom_message:
            details_text += f"\n\n**Custom Template**:\n```{self.custom_message[:150]}```"

        container.add_item(discord.ui.TextDisplay(details_text))
        container.add_item(discord.ui.Separator(visible=True))

        # Channel Select Row
        ch_row = discord.ui.ActionRow()
        ch_select = discord.ui.ChannelSelect(
            placeholder="Select destination channel...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        )
        ch_select.callback = self._on_channel_select
        ch_row.add_item(ch_select)
        container.add_item(ch_row)

        # Role Select Row
        role_row = discord.ui.ActionRow()
        role_select = discord.ui.RoleSelect(
            placeholder="Select optional ping role...",
            min_values=0,
            max_values=1,
        )
        role_select.callback = self._on_role_select
        role_row.add_item(role_select)
        container.add_item(role_row)

        # Buttons Row
        btn_row = discord.ui.ActionRow()
        save_btn = discord.ui.Button(
            label="Save & Activate Feed",
            style=discord.ButtonStyle.success,
            disabled=(self.selected_channel_id is None),
        )
        save_btn.callback = self._on_save
        btn_row.add_item(save_btn)

        cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel_btn.callback = self._on_cancel
        btn_row.add_item(cancel_btn)

        container.add_item(btn_row)
        self.add_item(container)

    async def _on_channel_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if interaction.data.get("values"):
            self.selected_channel_id = int(interaction.data["values"][0])
        self.build_components()
        await interaction.edit_original_response(view=self)

    async def _on_role_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        values = interaction.data.get("values", [])
        self.selected_role_id = int(values[0]) if values else None
        self.build_components()
        await interaction.edit_original_response(view=self)

    async def _on_save(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

        if not self.selected_channel_id:
            await interaction.followup.send("Please select a target channel first.", ephemeral=True)
            return

        db = await self.get_db()
        if not db:
            await interaction.followup.send("Database unavailable.", ephemeral=True)
            return

        count = await db.get_guild_feed_count(self.guild.id)
        max_feeds = hyperparams.FEEDS_MAX_PER_GUILD
        if count >= max_feeds:
            await interaction.followup.send(f"Feed limit reached ({max_feeds}).", ephemeral=True)
            return

        feed_id = await db.create_feed_subscription(
            guild_id=self.guild.id,
            channel_id=self.selected_channel_id,
            feed_type=self.feed_type,
            source_id=self.source_id,
            ping_role_id=self.selected_role_id,
            custom_message=self.custom_message,
            flair_filter=self.flair_filter,
        )

        # Seed existing items so only future updates trigger notifications
        try:
            if self.feed_type == "youtube":
                recent_videos = await YouTubeFeedService.fetch_channel_videos(self.source_id, limit=5)
                if recent_videos:
                    await db.mark_posts_seen(feed_id, [v.id for v in recent_videos])
            elif self.feed_type == "reddit":
                recent_posts = await RedditFeedService.fetch_subreddit_posts(self.source_id, limit=10)
                if recent_posts:
                    await db.mark_posts_seen(feed_id, [p.id for p in recent_posts])
            elif self.feed_type in ("github", "github_repo"):
                if ":" in self.source_id:
                    repo_path, subtype = self.source_id.split(":", 1)
                else:
                    repo_path, subtype = self.source_id, "releases"
                owner, repo = repo_path.split("/", 1)
                recent_items = await GitHubFeedService.fetch_repo_feed(owner, repo, subtype=subtype, limit=10)
                if recent_items:
                    await db.mark_posts_seen(feed_id, [it.id for it in recent_items])
            elif self.feed_type == "github_user":
                recent_items = await GitHubFeedService.fetch_user_feed(self.source_id, limit=10)
                if recent_items:
                    await db.mark_posts_seen(feed_id, [it.id for it in recent_items])
        except Exception:
            pass

        feeds = await db.get_guild_feed_subscriptions(self.guild.id)
        hub_view = FeedMainDashboardView(self.bot, self.author_id, self.guild, feeds, self.is_premium)
        await interaction.edit_original_response(view=hub_view)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        feeds = await db.get_guild_feed_subscriptions(self.guild.id) if db else []
        hub_view = FeedMainDashboardView(self.bot, self.author_id, self.guild, feeds, self.is_premium)
        await interaction.edit_original_response(view=hub_view)


# =====================================================================
# 3. MANAGE / DETAIL VIEW (COMPONENTS V2)
# =====================================================================

class FeedDetailManageView(BaseFeedView):
    """Manage single feed: pause, delete, edit flair/template, test post, and toggle webhook."""

    def __init__(self, bot: commands.Bot, author_id: int, guild: discord.Guild, feed: Any, is_premium: bool = False):
        super().__init__(bot, author_id, guild)
        self.feed = dict(feed)
        self.is_premium = is_premium
        self.build_components()

    def _get_platform_info(self) -> Tuple[str, str, discord.Color]:
        """Returns (platform_name, hyperlinked_title, accent_color)."""
        ftype = self.feed.get("feed_type", "reddit")
        source_id = self.feed.get("source_id", "")

        if ftype == "youtube":
            cached_title = YouTubeFeedService.get_cached_title(source_id)
            title = cached_title if cached_title else source_id
            return "YouTube", f"[{title}](https://youtube.com/channel/{source_id})", COLOR_YOUTUBE
        elif ftype in ("github", "github_repo"):
            if ":" in source_id:
                repo, subtype = source_id.split(":", 1)
            else:
                repo, subtype = source_id, "releases"
            return "GitHub", f"[{repo}](https://github.com/{repo}) ({subtype})", COLOR_GITHUB
        elif ftype == "github_user":
            clean_user = source_id.removeprefix("@")
            return "GitHub User", f"[@{clean_user}](https://github.com/{clean_user})", COLOR_GITHUB
        else:
            clean_sub = source_id.removeprefix("r/").removeprefix("/")
            return "Reddit", f"[r/{clean_sub}](https://reddit.com/r/{clean_sub})", COLOR_REDDIT

    def build_components(self) -> None:
        self.clear_items()
        platform_name, linked_title, accent_color = self._get_platform_info()
        container = discord.ui.Container(accent_color=accent_color)

        container.add_item(discord.ui.TextDisplay(f"### Manage Feed: {linked_title}\n*Feed #{self.feed['id']}*"))
        container.add_item(discord.ui.Separator(visible=True))

        status_str = "[Active]" if self.feed["enabled"] else "[Paused]"
        if self.feed.get("last_error"):
            status_str += f" [Error: {self.feed['last_error']}]"

        ch_mention = f"<#{self.feed['channel_id']}>"
        role_mention = f"<@&{self.feed['ping_role_id']}>" if self.feed.get("ping_role_id") else "*None*"
        flair_val = f"`{self.feed['flair_filter']}`" if self.feed.get("flair_filter") else "*All Flairs*"
        custom_msg = f"```{self.feed['custom_message']}```" if self.feed.get("custom_message") else "*Default Format*"
        wh_status = "Enabled" if self.feed.get("use_webhook") else "Disabled"
        delivered_count = self.feed.get("total_posts_delivered", 0)

        details_parts = [
            f"**Feed Properties & Stats**\n",
            f"{EMOJI_REPLYCONT} **Platform**: {platform_name}\n",
            f"{EMOJI_REPLYCONT} **Status**: `{status_str}`\n",
            f"{EMOJI_REPLYCONT} **Destination Channel**: {ch_mention}\n",
            f"{EMOJI_REPLYCONT} **Ping Role**: {role_mention}\n",
        ]
        if self.feed.get("feed_type") in ("reddit", "github", "github_repo"):
            details_parts.append(f"{EMOJI_REPLYCONT} **Filter**: {flair_val}\n")
        details_parts.append(f"{EMOJI_REPLYCONT} **Webhook Identity**: `{wh_status}`\n")
        details_parts.append(f"{EMOJI_REPLYCONT} **Total Delivered**: `{delivered_count:,}` posts\n")
        details_parts.append(f"{EMOJI_REPLY} **Custom Message**: {custom_msg}")

        container.add_item(discord.ui.TextDisplay("".join(details_parts)))
        container.add_item(discord.ui.Separator(visible=True))

        # Channel Selector for quick updating
        ch_row = discord.ui.ActionRow()
        ch_select = discord.ui.ChannelSelect(
            placeholder="Change target channel...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        )
        ch_select.callback = self._on_change_channel
        ch_row.add_item(ch_select)
        container.add_item(ch_row)

        # Action Buttons Row 1
        btn_row_1 = discord.ui.ActionRow()
        test_btn = discord.ui.Button(label="Test Post", style=discord.ButtonStyle.primary)
        test_btn.callback = self._on_test_post
        btn_row_1.add_item(test_btn)

        edit_btn = discord.ui.Button(label="Edit Settings", style=discord.ButtonStyle.secondary)
        edit_btn.callback = self._on_edit_modal
        btn_row_1.add_item(edit_btn)

        wh_label = "Webhook: ON" if self.feed.get("use_webhook") else "Webhook: OFF"
        wh_btn = discord.ui.Button(label=wh_label, style=discord.ButtonStyle.secondary)
        wh_btn.callback = self._on_toggle_webhook
        btn_row_1.add_item(wh_btn)

        container.add_item(btn_row_1)

        # Action Buttons Row 2
        btn_row_2 = discord.ui.ActionRow()
        pause_label = "Resume Feed" if not self.feed["enabled"] else "Pause Feed"
        pause_btn = discord.ui.Button(label=pause_label, style=discord.ButtonStyle.secondary)
        pause_btn.callback = self._on_toggle_pause
        btn_row_2.add_item(pause_btn)

        delete_btn = discord.ui.Button(label="Delete Feed", style=discord.ButtonStyle.danger)
        delete_btn.callback = self._on_delete
        btn_row_2.add_item(delete_btn)

        back_btn = discord.ui.Button(label="Back to Hub", style=discord.ButtonStyle.secondary)
        back_btn.callback = self._on_back
        btn_row_2.add_item(back_btn)

        container.add_item(btn_row_2)
        self.add_item(container)

    async def _on_toggle_webhook(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        new_wh = not self.feed.get("use_webhook", False)
        if db:
            await db.update_feed_subscription(self.feed["id"], use_webhook=new_wh)
        self.feed["use_webhook"] = new_wh
        self.build_components()
        await interaction.edit_original_response(view=self)

    async def _on_change_channel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if interaction.data.get("values"):
            new_ch_id = int(interaction.data["values"][0])
            db = await self.get_db()
            if db:
                await db.update_feed_subscription(self.feed["id"], channel_id=new_ch_id)
                self.feed["channel_id"] = new_ch_id
                await db.clear_feed_error(self.feed["id"])
                self.feed["last_error"] = None
            self.build_components()
            await interaction.edit_original_response(view=self)

    async def _on_test_post(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        channel = self.guild.get_channel(self.feed["channel_id"])
        if not channel:
            await interaction.followup.send("Target channel not found in this server.", ephemeral=True)
            return

        ftype = self.feed.get("feed_type", "reddit")
        if ftype == "youtube":
            videos = await YouTubeFeedService.fetch_channel_videos(self.feed["source_id"], limit=1)
            if not videos:
                await interaction.followup.send(f"Could not fetch any videos from YouTube channel `{self.feed['source_id']}`.", ephemeral=True)
                return
            content, embed = YouTubeFeedService.format_video_message(
                video=videos[0],
                custom_message=self.feed.get("custom_message"),
                ping_role_id=self.feed.get("ping_role_id"),
                is_test=True,
            )
            view = None
        elif ftype in ("github", "github_repo"):
            source_key = self.feed["source_id"]
            if ":" in source_key:
                repo_path, subtype = source_key.split(":", 1)
            else:
                repo_path, subtype = source_key, "releases"
            owner, repo = repo_path.split("/", 1)
            items = await GitHubFeedService.fetch_repo_feed(owner, repo, subtype=subtype, limit=1)
            if not items:
                await interaction.followup.send(f"Could not fetch any items from GitHub repository `{repo_path}`.", ephemeral=True)
                return
            content, embed, view = GitHubFeedService.format_github_message(
                item=items[0],
                custom_message=self.feed.get("custom_message"),
                ping_role_id=self.feed.get("ping_role_id"),
                is_test=True,
            )
        elif ftype == "github_user":
            username = self.feed["source_id"].removeprefix("@")
            items = await GitHubFeedService.fetch_user_feed(username, limit=1)
            if not items:
                await interaction.followup.send(f"Could not fetch any activity for GitHub user `@{username}`.", ephemeral=True)
                return
            content, embed, view = GitHubFeedService.format_github_message(
                item=items[0],
                custom_message=self.feed.get("custom_message"),
                ping_role_id=self.feed.get("ping_role_id"),
                is_test=True,
            )
        else:
            posts = await RedditFeedService.fetch_subreddit_posts(self.feed["source_id"], limit=1)
            if not posts:
                await interaction.followup.send(f"Could not fetch any posts from r/{self.feed['source_id']}.", ephemeral=True)
                return
            content, embed, view = RedditFeedService.format_post_message(
                post=posts[0],
                custom_message=self.feed.get("custom_message"),
                ping_role_id=self.feed.get("ping_role_id"),
                channel_is_nsfw=getattr(channel, "is_nsfw", lambda: False)(),
                is_test=True,
            )

        try:
            kwargs: Dict[str, Any] = {
                "content": content,
                "embed": embed,
                "allowed_mentions": discord.AllowedMentions.none(),
            }
            if view:
                kwargs["view"] = view
            await channel.send(**kwargs)
            await interaction.followup.send(f"Test message delivered to {channel.mention} (Pings suppressed).", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(f"Dexel lacks Send Messages or Embed Links permission in {channel.mention}.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"Failed to deliver test message: {e}", ephemeral=True)

    async def _on_edit_modal(self, interaction: discord.Interaction) -> None:
        modal = FeedEditConfigModal(self)
        await interaction.response.send_modal(modal)

    async def _on_toggle_pause(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        new_state = not self.feed["enabled"]
        if db:
            await db.update_feed_subscription(self.feed["id"], enabled=new_state)
            if new_state:
                await db.clear_feed_error(self.feed["id"])
                self.feed["last_error"] = None
        self.feed["enabled"] = new_state
        self.build_components()
        await interaction.edit_original_response(view=self)

    async def _on_delete(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        if db:
            await db.delete_feed_subscription(self.feed["id"])
            feeds = await db.get_guild_feed_subscriptions(self.guild.id)
            hub_view = FeedMainDashboardView(self.bot, self.author_id, self.guild, feeds, self.is_premium)
            await interaction.edit_original_response(view=hub_view)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        db = await self.get_db()
        feeds = await db.get_guild_feed_subscriptions(self.guild.id) if db else []
        hub_view = FeedMainDashboardView(self.bot, self.author_id, self.guild, feeds, self.is_premium)
        await interaction.edit_original_response(view=hub_view)


class FeedEditConfigModal(discord.ui.Modal, title="Edit Feed Settings"):
    def __init__(self, parent_view: FeedDetailManageView):
        super().__init__()
        self.parent_view = parent_view
        ftype = parent_view.feed.get("feed_type", "reddit")

        if ftype in ("reddit", "github", "github_repo"):
            self.flair_input = discord.ui.TextInput(
                label="Flair / Keyword Filter (Optional)",
                default=parent_view.feed.get("flair_filter") or "",
                placeholder="e.g. News, Update, patch",
                max_length=100,
                required=False,
            )
            self.add_item(self.flair_input)
        else:
            self.flair_input = None

        self.message_input = discord.ui.TextInput(
            label="Custom Message Template (Optional)",
            default=parent_view.feed.get("custom_message") or "",
            placeholder="{role} New post in {subreddit}: {title}\n{url}",
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        new_flair = self.flair_input.value.strip() if self.flair_input else None
        new_msg = self.message_input.value.strip() or None

        db = await self.parent_view.get_db()
        if db:
            updates: Dict[str, Any] = {"custom_message": new_msg}
            if self.flair_input:
                updates["flair_filter"] = new_flair
            await db.update_feed_subscription(self.parent_view.feed["id"], **updates)
            self.parent_view.feed["custom_message"] = new_msg
            if self.flair_input:
                self.parent_view.feed["flair_filter"] = new_flair

        self.parent_view.build_components()
        await interaction.edit_original_response(view=self.parent_view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        import logging
        logging.getLogger("dexel.feeds").error(f"Error in FeedEditConfigModal: {error}", exc_info=error)
        try:
            msg = "An error occurred while updating feed settings. Please try again."
            if not interaction.response.is_done():
                await interaction.response.send_message(msg, ephemeral=True)
            else:
                await interaction.followup.send(msg, ephemeral=True)
        except Exception:
            pass


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
