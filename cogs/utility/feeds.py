import asyncio
import logging
from typing import Any, Dict, List, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

import hyperparams
from cogs.utility.feeds_ui import FeedMainDashboardView
from utils.db import DatabaseManager
from utils.decorators import require_bot_in_guild
from utils.feeds_service import (
    GITHUB_LOGO_URL,
    GitHubFeedItem,
    GitHubFeedService,
    RedditFeedService,
    RedditPost,
    YouTubeFeedService,
    YouTubeVideo,
)
from utils.rate_limiter import command_cooldown
from utils.ui import (
    COLOR_DEFAULT,
    EMOJI_REPLY,
    EMOJI_REPLYCONT,
    create_v2_card_view,
)

logger = logging.getLogger("dexel.feeds")


class FeedsCog(commands.Cog):
    """Automated content feeds system supporting Reddit and future platforms."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.poll_all_feeds.start()
        self.daily_cleanup.start()

    def cog_unload(self) -> None:
        self.poll_all_feeds.cancel()
        self.daily_cleanup.cancel()

    async def _get_db(self) -> Optional[DatabaseManager]:
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "db_pool", None):
            db = DatabaseManager(self.bot.db_pool)
        return db

    # =========================================================================
    # SLASH COMMANDS
    # =========================================================================

    feed_group = app_commands.Group(
        name="feed",
        description="Automated content feed subscription management",
    )

    @feed_group.command(name="config", description="Configure and manage automated content feeds (Reddit, etc.)")
    @command_cooldown(1, 3.0)
    @require_bot_in_guild()
    async def feed_config(self, interaction: discord.Interaction) -> None:
        """Main dashboard for configuring feeds via Components V2."""
        await interaction.response.defer()

        if not interaction.guild or not interaction.user:
            await interaction.followup.send("This command must be run in a server.")
            return

        # Check permissions (Manage Server or Administrator)
        if isinstance(interaction.user, discord.Member) and not (
            interaction.user.guild_permissions.manage_guild or interaction.user.guild_permissions.administrator
        ):
            perm_view = create_v2_card_view(
                title="Missing Permissions",
                description="You need **Manage Server** permission to configure feeds.",
                accent_color=COLOR_DEFAULT,
            )
            await interaction.followup.send(view=perm_view)
            return

        db = await self._get_db()
        if not db:
            await interaction.followup.send("Database service unavailable.")
            return

        feeds = await db.get_guild_feed_subscriptions(interaction.guild.id)

        dashboard_view = FeedMainDashboardView(
            bot=self.bot,
            author_id=interaction.user.id,
            guild=interaction.guild,
            feeds=feeds,
        )
        await interaction.followup.send(view=dashboard_view)

    # =========================================================================
    # BACKGROUND POLLER TASK
    # =========================================================================

    @tasks.loop(minutes=hyperparams.FEED_POLL_INTERVAL_MINUTES)
    async def poll_all_feeds(self) -> None:
        """Centralized polling worker: every subscription is polled on the same flat cadence."""
        db = await self._get_db()
        if not db:
            return

        try:
            active_feeds = await db.get_all_active_feed_subscriptions()
            if not active_feeds:
                return

            # Group subscriptions by (feed_type, source_id)
            grouped_feeds: Dict[str, List[Any]] = {}
            for feed in active_feeds:
                key = f"{feed['feed_type']}:{feed['source_id']}"
                grouped_feeds.setdefault(key, []).append(feed)

            logger.info(
                f"Polling {len(grouped_feeds)} unique feed source(s) for {len(active_feeds)} active subscription(s)..."
            )

            for key, subs in grouped_feeds.items():
                feed_type, source_id = key.split(":", 1)

                if feed_type == "reddit":
                    await self._process_reddit_source(db, source_id, subs)
                elif feed_type == "youtube":
                    await self._process_youtube_source(db, source_id, subs)
                elif feed_type in ("github", "github_repo"):
                    await self._process_github_repo_source(db, source_id, subs)
                elif feed_type == "github_user":
                    await self._process_github_user_source(db, source_id, subs)

                # Short delay between unique source polls
                await asyncio.sleep(0.5)

        except Exception as e:
            logger.error(f"Unexpected error in feed polling task: {e}", exc_info=True)

    async def _process_youtube_source(self, db: DatabaseManager, channel_id: str, subs: List[Any]) -> None:
        """Fetches videos for a YouTube channel and fans out to subscriber channels."""
        videos = await YouTubeFeedService.fetch_channel_videos(channel_id, limit=5)
        if not videos:
            return

        for sub in subs:
            try:
                guild = self.bot.get_guild(sub["guild_id"])
                if not guild:
                    continue

                channel = guild.get_channel(sub["channel_id"])
                if not channel:
                    await db.record_feed_error(sub["id"], "Channel not found / deleted")
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.view_channel):
                    await db.record_feed_error(sub["id"], "Missing Send Messages permission")
                    continue

                all_vids = [v.id for v in videos]
                seen_vids = await db.get_seen_post_ids(sub["id"], all_vids)
                unseen = [v for v in videos if v.id not in seen_vids]

                if not unseen:
                    await db.clear_feed_error(sub["id"])
                    continue

                # Process from oldest unseen to newest
                unseen.reverse()

                for vid in unseen:
                    content, embed = YouTubeFeedService.format_video_message(
                        video=vid,
                        custom_message=sub.get("custom_message"),
                        ping_role_id=sub.get("ping_role_id"),
                    )

                    allowed_mentions = discord.AllowedMentions.none()
                    if sub.get("ping_role_id"):
                        role = guild.get_role(sub["ping_role_id"])
                        if role:
                            allowed_mentions = discord.AllowedMentions(roles=[role])

                    dispatched = False

                    if sub.get("use_webhook") and hasattr(channel, "webhooks"):
                        try:
                            wh = await self._get_or_create_webhook(channel)
                            if wh:
                                await wh.send(
                                    content=content,
                                    username=f"YouTube | {vid.channel_title}"[:32],
                                    avatar_url="https://www.gstatic.com/youtube/img/branding/youtubelogo/1x/youtubelogo_64dp.png",
                                    allowed_mentions=allowed_mentions,
                                )
                                dispatched = True
                        except Exception as wh_err:
                            logger.debug(f"Webhook dispatch failed for YouTube: {wh_err}")

                    if not dispatched:
                        await channel.send(
                            content=content,
                            embed=embed,
                            allowed_mentions=allowed_mentions,
                        )

                    # Mark as Seen, increment delivered stats & clear error
                    await db.mark_posts_seen(sub["id"], [vid.id])
                    await db.increment_feed_posts_delivered(sub["id"], 1)
                    await db.clear_feed_error(sub["id"])

                    await asyncio.sleep(1.0)

            except discord.NotFound:
                await db.record_feed_error(sub["id"], "Channel deleted")
            except discord.Forbidden:
                await db.record_feed_error(sub["id"], "Missing channel permissions")
            except Exception as sub_err:
                logger.warning(f"Error dispatching YouTube feed #{sub['id']}: {sub_err}")
                await db.record_feed_error(sub["id"], f"Dispatch error: {str(sub_err)[:50]}")

    async def _process_reddit_source(self, db: DatabaseManager, subreddit: str, subs: List[Any]) -> None:
        """Fetches posts for a single subreddit and fans out to all subscriber channels."""
        posts = await RedditFeedService.fetch_subreddit_posts(subreddit, limit=10)
        if not posts:
            return

        for sub in subs:
            try:
                guild = self.bot.get_guild(sub["guild_id"])
                if not guild:
                    # Bot might no longer be in the guild
                    continue

                channel = guild.get_channel(sub["channel_id"])
                if not channel:
                    await db.record_feed_error(sub["id"], "Channel not found / deleted")
                    continue

                # Check bot permissions in target channel
                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    await db.record_feed_error(sub["id"], "Missing Send Messages / Embed Links")
                    continue

                # Find unseen posts
                all_pids = [p.id for p in posts]
                seen_pids = await db.get_seen_post_ids(sub["id"], all_pids)
                unseen = [p for p in posts if p.id not in seen_pids]

                if not unseen:
                    # All current posts seen, clear any past transient error
                    await db.clear_feed_error(sub["id"])
                    continue

                # Process from oldest unseen to newest
                unseen.reverse()

                for post in unseen:
                    # 1. Flair Filter Check
                    if sub.get("flair_filter"):
                        allowed_flairs = [f.strip().lower() for f in sub["flair_filter"].split(",") if f.strip()]
                        post_flair = (post.flair or "").strip().lower()
                        if not any(f in post_flair for f in allowed_flairs):
                            # Skip this post due to flair filter and mark as seen
                            await db.mark_posts_seen(sub["id"], [post.id])
                            continue

                    # 2. Format Message & Embed
                    channel_is_nsfw = getattr(channel, "is_nsfw", lambda: False)()
                    content, embed, view = RedditFeedService.format_post_message(
                        post=post,
                        custom_message=sub.get("custom_message"),
                        ping_role_id=sub.get("ping_role_id"),
                        channel_is_nsfw=channel_is_nsfw,
                    )

                    if not content and not embed:
                        await db.mark_posts_seen(sub["id"], [post.id])
                        continue

                    # 3. Configure Allowed Mentions
                    allowed_mentions = discord.AllowedMentions.none()
                    if sub.get("ping_role_id"):
                        role = guild.get_role(sub["ping_role_id"])
                        if role:
                            allowed_mentions = discord.AllowedMentions(roles=[role])

                    # 4. Dispatch to Channel or Webhook
                    dispatched = False

                    if sub.get("use_webhook") and hasattr(channel, "webhooks"):
                        try:
                            wh = await self._get_or_create_webhook(channel)
                            if wh:
                                await wh.send(
                                    content=content,
                                    embed=embed,
                                    username=f"r/{sub['source_id']}",
                                    avatar_url="https://www.redditstatic.com/icon.png",
                                    allowed_mentions=allowed_mentions,
                                )
                                dispatched = True
                        except Exception as wh_err:
                            logger.debug(f"Webhook dispatch failed, falling back to standard send: {wh_err}")

                    if not dispatched:
                        await channel.send(
                            content=content,
                            embed=embed,
                            allowed_mentions=allowed_mentions,
                        )

                    # 5. Mark as Seen in DB, Update Stats & Clear Errors
                    await db.mark_posts_seen(sub["id"], [post.id])
                    await db.increment_feed_posts_delivered(sub["id"], 1)
                    await db.clear_feed_error(sub["id"])

                    # Tiny sleep to avoid Discord channel burst rate limits
                    await asyncio.sleep(1.0)

            except discord.NotFound:
                await db.record_feed_error(sub["id"], "Channel deleted")
    async def _process_github_repo_source(self, db: DatabaseManager, source_key: str, subs: List[Any]) -> None:
        """Fetches items for a GitHub repository feed and fans out to subscriber channels."""
        if ":" in source_key:
            repo_path, subtype = source_key.split(":", 1)
        else:
            repo_path, subtype = source_key, "releases"

        if "/" not in repo_path:
            return

        owner, repo = repo_path.split("/", 1)
        items = await GitHubFeedService.fetch_repo_feed(owner, repo, subtype=subtype, limit=10)
        if not items:
            return

        for sub in subs:
            try:
                guild = self.bot.get_guild(sub["guild_id"])
                if not guild:
                    continue

                channel = guild.get_channel(sub["channel_id"])
                if not channel:
                    await db.record_feed_error(sub["id"], "Channel not found / deleted")
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    await db.record_feed_error(sub["id"], "Missing Send Messages / Embed Links")
                    continue

                all_ids = [it.id for it in items]
                seen_ids = await db.get_seen_post_ids(sub["id"], all_ids)
                unseen = [it for it in items if it.id not in seen_ids]

                if not unseen:
                    await db.clear_feed_error(sub["id"])
                    continue

                unseen.reverse()

                for item in unseen:
                    if sub.get("flair_filter"):
                        filters = [f.strip().lower() for f in sub["flair_filter"].split(",") if f.strip()]
                        combined_text = f"{item.title} {item.tag_name or ''} {item.content_summary}".lower()
                        if not any(f in combined_text for f in filters):
                            await db.mark_posts_seen(sub["id"], [item.id])
                            continue

                    content, embed, view = GitHubFeedService.format_github_message(
                        item=item,
                        custom_message=sub.get("custom_message"),
                        ping_role_id=sub.get("ping_role_id"),
                    )

                    allowed_mentions = discord.AllowedMentions.none()
                    if sub.get("ping_role_id"):
                        role = guild.get_role(sub["ping_role_id"])
                        if role:
                            allowed_mentions = discord.AllowedMentions(roles=[role])

                    dispatched = False

                    if sub.get("use_webhook") and hasattr(channel, "webhooks"):
                        try:
                            wh = await self._get_or_create_webhook(channel)
                            if wh:
                                await wh.send(
                                    content=content,
                                    embed=embed,
                                    view=view,
                                    username=f"GitHub | {repo_path}"[:32],
                                    avatar_url=item.author_avatar or GITHUB_LOGO_URL,
                                    allowed_mentions=allowed_mentions,
                                )
                                dispatched = True
                        except Exception as wh_err:
                            logger.debug(f"Webhook dispatch failed for GitHub: {wh_err}")

                    if not dispatched:
                        await channel.send(
                            content=content,
                            embed=embed,
                            view=view,
                            allowed_mentions=allowed_mentions,
                        )

                    await db.mark_posts_seen(sub["id"], [item.id])
                    await db.increment_feed_posts_delivered(sub["id"], 1)
                    await db.clear_feed_error(sub["id"])
                    await asyncio.sleep(1.0)

            except discord.NotFound:
                await db.record_feed_error(sub["id"], "Channel deleted")
            except discord.Forbidden:
                await db.record_feed_error(sub["id"], "Missing channel permissions")
            except Exception as sub_err:
                logger.warning(f"Error dispatching GitHub repo feed #{sub['id']}: {sub_err}")
                await db.record_feed_error(sub["id"], f"Dispatch error: {str(sub_err)[:50]}")

    async def _process_github_user_source(self, db: DatabaseManager, username: str, subs: List[Any]) -> None:
        """Fetches public activity for a GitHub user and fans out to subscriber channels."""
        clean_user = username.strip().removeprefix("@")
        items = await GitHubFeedService.fetch_user_feed(clean_user, limit=10)
        if not items:
            return

        for sub in subs:
            try:
                guild = self.bot.get_guild(sub["guild_id"])
                if not guild:
                    continue

                channel = guild.get_channel(sub["channel_id"])
                if not channel:
                    await db.record_feed_error(sub["id"], "Channel not found / deleted")
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    await db.record_feed_error(sub["id"], "Missing Send Messages / Embed Links")
                    continue

                all_ids = [it.id for it in items]
                seen_ids = await db.get_seen_post_ids(sub["id"], all_ids)
                unseen = [it for it in items if it.id not in seen_ids]

                if not unseen:
                    await db.clear_feed_error(sub["id"])
                    continue

                unseen.reverse()

                for item in unseen:
                    content, embed, view = GitHubFeedService.format_github_message(
                        item=item,
                        custom_message=sub.get("custom_message"),
                        ping_role_id=sub.get("ping_role_id"),
                    )

                    allowed_mentions = discord.AllowedMentions.none()
                    if sub.get("ping_role_id"):
                        role = guild.get_role(sub["ping_role_id"])
                        if role:
                            allowed_mentions = discord.AllowedMentions(roles=[role])

                    dispatched = False

                    if sub.get("use_webhook") and hasattr(channel, "webhooks"):
                        try:
                            wh = await self._get_or_create_webhook(channel)
                            if wh:
                                await wh.send(
                                    content=content,
                                    embed=embed,
                                    view=view,
                                    username=f"GitHub | @{clean_user}"[:32],
                                    avatar_url=item.author_avatar or GITHUB_LOGO_URL,
                                    allowed_mentions=allowed_mentions,
                                )
                                dispatched = True
                        except Exception as wh_err:
                            logger.debug(f"Webhook dispatch failed for GitHub User: {wh_err}")

                    if not dispatched:
                        await channel.send(
                            content=content,
                            embed=embed,
                            view=view,
                            allowed_mentions=allowed_mentions,
                        )

                    await db.mark_posts_seen(sub["id"], [item.id])
                    await db.increment_feed_posts_delivered(sub["id"], 1)
                    await db.clear_feed_error(sub["id"])
                    await asyncio.sleep(1.0)

            except discord.NotFound:
                await db.record_feed_error(sub["id"], "Channel deleted")
            except discord.Forbidden:
                await db.record_feed_error(sub["id"], "Missing channel permissions")
            except Exception as sub_err:
                logger.warning(f"Error dispatching GitHub user feed #{sub['id']}: {sub_err}")
                await db.record_feed_error(sub["id"], f"Dispatch error: {str(sub_err)[:50]}")

    async def _get_or_create_webhook(self, channel: Any) -> Optional[discord.Webhook]:
        """Gets or creates a webhook for branded identity feeds."""
        try:
            webhooks = await channel.webhooks()
            for wh in webhooks:
                if wh.name == "Dexel-Feeds":
                    return wh
            if len(webhooks) < 15:
                return await channel.create_webhook(name="Dexel-Feeds", reason="Dexel Feeds Identity")
        except Exception:
            pass
        return None

    @poll_all_feeds.before_loop
    async def before_poll_all_feeds(self) -> None:
        await self.bot.wait_until_ready()

    # =========================================================================
    # DAILY MAINTENANCE TASK
    # =========================================================================

    @tasks.loop(hours=24)
    async def daily_cleanup(self) -> None:
        """Prunes seen post tracking records older than 7 days."""
        db = await self._get_db()
        if db:
            try:
                pruned = await db.prune_old_seen_posts(days=7)
                if pruned > 0:
                    logger.info(f"Daily maintenance: Pruned {pruned} old feed seen post record(s).")
            except Exception as e:
                logger.error(f"Error during feed seen post cleanup: {e}")

    @daily_cleanup.before_loop
    async def before_daily_cleanup(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FeedsCog(bot))
