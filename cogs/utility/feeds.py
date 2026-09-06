import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import asyncpg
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
    COLOR_PREMIUM,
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
        if hasattr(self.bot, "get_db"):
            return await self.bot.get_db()
        db = getattr(self.bot, "db_manager", None)
        if not db and getattr(self.bot, "supabase_db", None):
            db = DatabaseManager(self.bot.supabase_db)
        return db

    # =========================================================================
    # SLASH COMMANDS
    # =========================================================================

    feed_group = app_commands.Group(
        name="feed",
        description="Automated content feed subscription management",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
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
        is_premium = await db.is_premium(interaction.guild.id)

        dashboard_view = FeedMainDashboardView(
            bot=self.bot,
            author_id=interaction.user.id,
            guild=interaction.guild,
            feeds=feeds,
            is_premium=is_premium,
        )
        await interaction.followup.send(view=dashboard_view)

    # =========================================================================
    # BACKGROUND POLLER TASK (1m for Premium, 10m for Standard)
    # =========================================================================

    _poll_tick: int = 0
    _webhook_cache: Dict[int, Tuple[discord.Webhook, float]] = {}

    @tasks.loop(minutes=hyperparams.FEED_POLL_INTERVAL_MINUTES)
    async def poll_all_feeds(self) -> None:
        """Centralized polling worker for content feeds."""
        db = await self._get_db()
        if not db:
            return

        try:
            active_feeds = await db.get_all_active_feed_subscriptions()
            if not active_feeds:
                return

            due_feeds = active_feeds

            if not due_feeds:
                return

            # Group subscriptions by (feed_type, source_id)
            grouped_feeds: Dict[str, List[Any]] = {}
            for feed in due_feeds:
                key = f"{feed['feed_type']}:{feed['source_id']}"
                grouped_feeds.setdefault(key, []).append(feed)

            logger.debug(
                f"Polling {len(grouped_feeds)} unique feed source(s) for {len(due_feeds)} active subscription(s) "
                f"(Tick #{self._poll_tick}, 10m_tick={is_ten_min_tick})..."
            )

            sem = asyncio.Semaphore(5)

            async def _poll_source(key: str, subs: List[Any]) -> None:
                async with sem:
                    feed_type, source_id = key.split(":", 1)
                    try:
                        if feed_type == "reddit":
                            await self._process_reddit_source(db, source_id, subs)
                        elif feed_type == "youtube":
                            await self._process_youtube_source(db, source_id, subs)
                        elif feed_type in ("github", "github_repo"):
                            await self._process_github_repo_source(db, source_id, subs)
                        elif feed_type == "github_user":
                            await self._process_github_user_source(db, source_id, subs)
                    except Exception as src_err:
                        logger.warning(f"Error polling feed source {key}: {src_err}")

            await asyncio.gather(*[_poll_source(k, s) for k, s in grouped_feeds.items()], return_exceptions=True)
        except (
            asyncpg.PostgresConnectionError,
            asyncpg.ConnectionDoesNotExistError,
            asyncpg.QueryCanceledError,
            ConnectionResetError,
            TimeoutError,
            asyncio.TimeoutError,
            OSError,
        ) as conn_err:
            logger.warning(f"[Feeds] Transient database connection issue during feed polling (will retry next tick): {conn_err}")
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
                    logger.info(f"[Feeds] Channel {sub['channel_id']} not found in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.view_channel):
                    logger.info(f"[Feeds] Lacking send/view permissions in channel {sub['channel_id']} in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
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

                    is_prem = await db.is_premium(guild.id)
                    dispatched = False

                    if sub.get("use_webhook") and is_prem and hasattr(channel, "webhooks"):
                        try:
                            wh = await self._get_or_create_webhook(channel)
                            if wh:
                                await wh.send(
                                    content=content,
                                    username=f"YouTube | {vid.channel_title}"[:32],
                                    avatar_url="https://www.gstatic.com/youtube/img/branding/youtubelogo/1x/youtubelogo_64dp.png",
                                    allowed_mentions=allowed_mentions,
                                    embed=embed,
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

                    # Mark as Seen, increment delivered stats & clear error atomically
                    await db.record_feed_posts_delivered(sub["id"], [vid.id])
                    await asyncio.sleep(0.5)

            except (discord.NotFound, discord.Forbidden) as access_err:
                logger.info(f"[Feeds] Channel {sub['channel_id']} in guild {sub['guild_id']} deleted/forbidden (404/403: {access_err}). Deleting feed #{sub['id']}.")
                await db.delete_feed_subscription(sub["id"], sub["guild_id"])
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
                    continue

                channel = guild.get_channel(sub["channel_id"])
                if not channel:
                    logger.info(f"[Feeds] Channel {sub['channel_id']} not found in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
                    continue

                # Check bot permissions in target channel
                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    logger.info(f"[Feeds] Lacking send/view/embed permissions in channel {sub['channel_id']} in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
                    continue

                # Find unseen posts
                all_pids = [p.id for p in posts]
                seen_pids = await db.get_seen_post_ids(sub["id"], all_pids)
                unseen = [p for p in posts if p.id not in seen_pids]

                if not unseen:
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

                    # 5. Mark as Seen in DB, Update Stats & Clear Errors atomically
                    await db.record_feed_posts_delivered(sub["id"], [post.id])
                    await asyncio.sleep(0.5)

            except (discord.NotFound, discord.Forbidden) as access_err:
                logger.info(f"[Feeds] Channel {sub['channel_id']} in guild {sub['guild_id']} deleted/forbidden (404/403: {access_err}). Deleting feed #{sub['id']}.")
                await db.delete_feed_subscription(sub["id"], sub["guild_id"])
            except Exception as sub_err:
                logger.warning(f"Error dispatching Reddit feed #{sub['id']}: {sub_err}")
                await db.record_feed_error(sub["id"], f"Dispatch error: {str(sub_err)[:50]}")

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
                    logger.info(f"[Feeds] Channel {sub['channel_id']} not found in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    logger.info(f"[Feeds] Lacking send/view/embed permissions in channel {sub['channel_id']} in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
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

                    await db.record_feed_posts_delivered(sub["id"], [item.id])
                    await asyncio.sleep(0.5)

            except (discord.NotFound, discord.Forbidden) as access_err:
                logger.info(f"[Feeds] Channel {sub['channel_id']} in guild {sub['guild_id']} deleted/forbidden (404/403: {access_err}). Deleting feed #{sub['id']}.")
                await db.delete_feed_subscription(sub["id"], sub["guild_id"])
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
                    logger.info(f"[Feeds] Channel {sub['channel_id']} not found in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
                    continue

                my_perms = channel.permissions_for(guild.me)
                if not (my_perms.send_messages and my_perms.embed_links and my_perms.view_channel):
                    logger.info(f"[Feeds] Lacking send/view/embed permissions in channel {sub['channel_id']} in guild {guild.id}. Deleting feed #{sub['id']}.")
                    await db.delete_feed_subscription(sub["id"], sub["guild_id"])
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

                    await db.record_feed_posts_delivered(sub["id"], [item.id])
                    await asyncio.sleep(0.5)

            except (discord.NotFound, discord.Forbidden) as access_err:
                logger.info(f"[Feeds] Channel {sub['channel_id']} in guild {sub['guild_id']} deleted/forbidden (404/403: {access_err}). Deleting feed #{sub['id']}.")
                await db.delete_feed_subscription(sub["id"], sub["guild_id"])
            except Exception as sub_err:
                logger.warning(f"Error dispatching GitHub user feed #{sub['id']}: {sub_err}")
                await db.record_feed_error(sub["id"], f"Dispatch error: {str(sub_err)[:50]}")

    async def _get_or_create_webhook(self, channel: Any) -> Optional[discord.Webhook]:
        """Gets or creates a webhook for branded identity feeds with in-memory TTL caching."""
        ch_id = getattr(channel, "id", None)
        now = time.time()

        if ch_id and ch_id in self._webhook_cache:
            wh, expires_at = self._webhook_cache[ch_id]
            if now < expires_at:
                return wh

        try:
            webhooks = await channel.webhooks()
            for wh in webhooks:
                if wh.name == "Dexel-Feeds":
                    if ch_id:
                        self._webhook_cache[ch_id] = (wh, now + 3600.0)
                    return wh
            if len(webhooks) < 15:
                wh = await channel.create_webhook(name="Dexel-Feeds", reason="Dexel Premium Feeds Identity")
                if ch_id and wh:
                    self._webhook_cache[ch_id] = (wh, now + 3600.0)
                return wh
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
        """Prunes seen post tracking records older than 14 days while protecting recent entries."""
        db = await self._get_db()
        if db:
            try:
                pruned = await db.prune_old_seen_posts(days=14)
                if pruned > 0:
                    logger.info(f"Daily maintenance: Pruned {pruned} old feed seen post record(s).")
            except Exception as e:
                logger.error(f"Error during feed seen post cleanup: {e}")

    @daily_cleanup.before_loop
    async def before_daily_cleanup(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(FeedsCog(bot))
