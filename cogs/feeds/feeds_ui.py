"""`/feeds` panel, built on utils.modules.panel (a collection module: a list of subscriptions).

Home lists the feeds. Add feed: pick a platform, enter the source in a modal, then pick the channel and an
optional ping role. Manage feeds opens one feed. Adding and removing go through utils.feeds_service
(any other caller uses the same functions).
"""

from typing import Any, Dict, List, Optional, Tuple

import discord
import hyperparams
from discord.ext import commands

from utils.config_cache import ConfigCacheManager
from utils.feeds_service import (
    FEED_LIMIT,
    GitHubFeedService,
    RedditFeedService,
    YouTubeFeedService,
    add_feed_subscription,
    feed_source_url,
    remove_feed_subscription,
    resolve_feed_source,
    split_github_repo_source,
)
from utils.mentions import can_mention_role
from utils.modules.panel import SetupPanel, _get_db, send_result, settings_grid, tree
from utils.ui import ModernModal, confirm_in_place, empty_hint, icon_button, nav_row

PLATFORMS = {
    "reddit": "Reddit",
    "youtube": "YouTube",
    "github": "GitHub repo",
    "github_repo": "GitHub repo",
    "github_user": "GitHub user",
}
FILTER_TYPES = ("reddit", "github", "github_repo")
FEED_CHANNEL_TYPES = [discord.ChannelType.text, discord.ChannelType.news]


def source_label(feed: Dict[str, Any], link: bool = True) -> str:
    """'r/gaming', 'owner/repo (releases)', '@user' or the YouTube channel title, linked when `link`."""
    ftype, source_id = feed.get("feed_type", "reddit"), str(feed.get("source_id", ""))
    if ftype == "youtube":
        name = YouTubeFeedService.get_cached_title(source_id) or source_id
    elif ftype in ("github", "github_repo"):
        repo, sub = split_github_repo_source(source_id)
        name = f"{repo} ({sub})"
    elif ftype == "github_user":
        name = f"@{source_id.removeprefix('@')}"
    else:
        name = f"r/{source_id.removeprefix('r/').removeprefix('/')}"
    url = feed_source_url(ftype if ftype != "github" else "github_repo", source_id)
    return f"[{name}]({url})" if link and url else name


def feed_state(feed: Dict[str, Any]) -> str:
    if feed.get("last_error"):
        return "Error"
    return "On" if feed.get("enabled") else "Paused"


async def send_test_post(feed: Dict[str, Any], channel: Any) -> Tuple[bool, str]:
    """Posts the newest item of a feed's source in `channel` with pings suppressed."""
    ftype, source = feed.get("feed_type", "reddit"), feed["source_id"]
    common = dict(custom_message=feed.get("custom_message"), ping_role_id=feed.get("ping_role_id"), is_test=True)
    view = None
    if ftype == "youtube":
        videos = await YouTubeFeedService.fetch_channel_videos(source, limit=1)
        if not videos:
            return False, "Couldn't fetch any videos from that YouTube channel."
        content, embed = YouTubeFeedService.format_video_message(video=videos[0], **common)
    elif ftype in ("github", "github_repo"):
        repo_path, subtype = split_github_repo_source(source)
        owner, repo = repo_path.split("/", 1)
        items = await GitHubFeedService.fetch_repo_feed(owner, repo, subtype=subtype, limit=1)
        if not items:
            return False, f"Couldn't fetch anything from {repo_path}."
        content, embed, view = GitHubFeedService.format_github_message(item=items[0], **common)
    elif ftype == "github_user":
        username = source.removeprefix("@")
        items = await GitHubFeedService.fetch_user_feed(username, limit=1)
        if not items:
            return False, f"Couldn't fetch any activity for @{username}."
        content, embed, view = GitHubFeedService.format_github_message(item=items[0], **common)
    else:
        posts = await RedditFeedService.fetch_subreddit_posts(source, limit=1)
        if not posts:
            return False, f"Couldn't fetch any posts from r/{source}."
        content, embed, view = RedditFeedService.format_post_message(
            post=posts[0], channel_is_nsfw=getattr(channel, "is_nsfw", lambda: False)(), **common)
    kwargs: Dict[str, Any] = {"content": content, "embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
    if view:
        kwargs["view"] = view
    try:
        await channel.send(**kwargs)
    except discord.Forbidden:
        return False, f"Dexel needs Send Messages and Embed Links in {channel.mention}."
    except discord.HTTPException as e:
        return False, f"Couldn't send the test post: {e.text or e}"
    return True, f"Test post sent to {channel.mention}. Pings were left out."


# --- modals --------------------------------------------------------------------------------------

class FeedSourceModal(ModernModal):
    """Asks for the source of a new feed; the panel then shows the channel picker."""

    def __init__(self, panel: "FeedsSetupPanel", platform: str):
        super().__init__(title=f"Add a {PLATFORMS[platform]} feed")
        self.panel, self.platform = panel, platform
        source = {
            "reddit": ("Subreddit", "gaming, memes or technology", 32),
            "youtube": ("YouTube channel", "@mkbhd, a channel link or its ID", 120),
            "github_repo": ("Repository", "owner/repo or a GitHub link", 100),
            "github_user": ("GitHub user", "torvalds or a profile link", 60),
        }[platform]
        self.source = discord.ui.TextInput(label=source[0], placeholder=source[1], max_length=source[2])
        self.add_item(self.source)
        self.subtype = None
        if platform == "github_repo":
            self.subtype = discord.ui.TextInput(label="Post on", placeholder="releases, commits, tags or wiki",
                                                default="releases", max_length=20)
            self.add_item(self.subtype)
        self.filter = None
        if platform in FILTER_TYPES:
            self.filter = discord.ui.TextInput(
                label="Only posts matching (optional)", required=False, max_length=100,
                placeholder="Flairs or keywords, comma separated" if platform == "reddit" else "Keywords, comma separated",
            )
            self.add_item(self.filter)
        self.message = discord.ui.TextInput(
            label="Custom message (optional)", style=discord.TextStyle.paragraph, required=False, max_length=500,
            placeholder="{role} {title}\n{url}",
        )
        self.add_item(self.message)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        subtype = (self.subtype.value.strip().lower() if self.subtype else "") or "releases"
        ok, error, ftype, source_id, title = await resolve_feed_source(
            self.platform, self.source.value.strip(), github_subtype=subtype, strict=False)
        if not ok:
            await send_result(interaction, error, ok=False)
            return
        self.panel.draft = {
            "feed_type": ftype,
            "source_id": source_id,
            "title": title or source_id,
            "filter": (self.filter.value.strip() if self.filter else "") or None,
            "message": self.message.value.strip() or None,
            "channel_id": None,
            "role_id": None,
        }
        await self.panel.go(interaction, "target")


class FeedEditModal(ModernModal, title="Feed settings"):
    def __init__(self, panel: "FeedsSetupPanel", feed: Dict[str, Any]):
        super().__init__()
        self.panel, self.feed = panel, feed
        self.filter = None
        if feed.get("feed_type") in FILTER_TYPES:
            self.filter = discord.ui.TextInput(label="Only posts matching (optional)", required=False, max_length=100,
                                               default=feed.get("flair_filter") or None,
                                               placeholder="Flairs or keywords, comma separated")
            self.add_item(self.filter)
        self.message = discord.ui.TextInput(label="Custom message (optional)", style=discord.TextStyle.paragraph,
                                            required=False, max_length=500, default=feed.get("custom_message") or None,
                                            placeholder="{role} {title}\n{url}")
        self.add_item(self.message)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        updates: Dict[str, Any] = {"custom_message": self.message.value.strip() or None}
        if self.filter is not None:
            updates["flair_filter"] = self.filter.value.strip() or None
        await self.panel.update_feed(interaction, "Feed settings saved.", **updates)


# --- panel ---------------------------------------------------------------------------------------

class FeedsSetupPanel(SetupPanel):
    module = "feeds"
    title = "Feeds"
    about = (
        "Follow a subreddit, a YouTube channel, or a GitHub repo or user.",
        "Dexel checks them on its own and posts new items in the channel you pick.",
        "You can ping a role, filter by flair or keyword, and write your own message.",
        f"Each server can have up to {FEED_LIMIT} feeds; every feed is checked every "
        f"{hyperparams.FEED_POLL_INTERVAL_MINUTES} minutes.",
    )

    def __init__(self, bot: Any, author_id: int, guild: discord.Guild, cfg: Dict[str, Any],
                 feeds: List[Any]):
        self.feeds: List[Dict[str, Any]] = [dict(f) for f in feeds]
        self.feed_id: Optional[int] = None
        self.draft: Dict[str, Any] = {}
        super().__init__(bot, author_id, guild, cfg)

    @classmethod
    async def open(cls, interaction: discord.Interaction, bot: Any) -> "FeedsSetupPanel":
        db = _get_db(bot)
        guild = interaction.guild
        cfg = await db.get_module_config(cls.module, guild.id)
        panel = cls(bot, interaction.user.id, guild, cfg, await db.get_guild_feed_subscriptions(guild.id))
        await interaction.response.send_message(view=panel)
        try:
            panel.message = await interaction.original_response()
        except discord.HTTPException:
            pass
        return panel

    async def reload(self) -> None:
        await super().reload()
        self.feeds = [dict(f) for f in await self.db.get_guild_feed_subscriptions(self.guild.id)]

    @property
    def limit(self) -> int:
        return FEED_LIMIT

    @property
    def feed(self) -> Optional[Dict[str, Any]]:
        return next((f for f in self.feeds if int(f["id"]) == self.feed_id), None)

    def invalidate(self) -> None:
        ConfigCacheManager.invalidate_guild(self.bot, self.guild.id, self.module)

    # --- home ---
    def status(self) -> str:
        n = len(self.feeds)
        if not self.cfg.get("enabled"):
            return "**Feeds are off.** Turn them on to start posting updates."
        if n:
            errors = sum(1 for f in self.feeds if f.get("last_error"))
            extra = f" {errors} need{'s' if errors == 1 else ''} a look." if errors else ""
            return f"**Feeds are on.** {n} feed{'s' if n != 1 else ''} posting updates.{extra}"
        return "**Feeds are on.** Add a feed to start posting updates."

    def _list_block(self) -> discord.ui.TextDisplay:
        if not self.feeds:
            return discord.ui.TextDisplay(empty_hint("No feeds yet. Press Add feed to follow something."))
        lines = [
            f"{PLATFORMS.get(f.get('feed_type'), 'Feed')} {source_label(f)} in <#{f['channel_id']}> · {feed_state(f)}"
            for f in self.feeds[:12]
        ]
        if len(self.feeds) > 12:
            lines.append(f"and {len(self.feeds) - 12} more")
        text = f"**Feeds** ({len(self.feeds)} of {self.limit})\n" + tree(lines)
        return discord.ui.TextDisplay(text[:3900])

    def page_home(self) -> List[Any]:
        room = len(self.feeds) < self.limit
        return [
            self.header(self.status()),
            self.about_block(),
            self._list_block(),
            discord.ui.Separator(visible=True),
            nav_row(
                self.page_button("Add feed", "plus", "add",
                                 discord.ButtonStyle.primary if room else discord.ButtonStyle.secondary),
                self.page_button("Manage feeds", "list", "manage"),
                self.gate_button(),
                self.more_button(),
            ),
        ]

    # --- add ---
    def page_add(self) -> List[Any]:
        full = len(self.feeds) >= self.limit
        if full:
            status = f"**All {self.limit} feeds are in use.** Delete one to add another."
        else:
            status = "**Pick a platform.** You enter the source next, then pick a channel."

        def platform_button(key: str, icon_name: str) -> discord.ui.Button:
            async def ask(interaction: discord.Interaction) -> None:
                await interaction.response.send_modal(FeedSourceModal(self, key))
            return icon_button(PLATFORMS[key], icon_name, callback=ask, disabled=full)

        return [
            self.header(status, page="Add a feed"),
            discord.ui.TextDisplay(tree([
                "**Reddit**: new posts from a subreddit, with image and video previews",
                "**YouTube**: new uploads from a channel",
                "**GitHub repo**: releases, commits, tags or wiki edits",
                "**GitHub user**: public activity like new repos, stars and pull requests",
            ])),
            discord.ui.Separator(visible=True),
            nav_row(
                platform_button("reddit", "message"),
                platform_button("youtube", "play"),
                platform_button("github_repo", "folder"),
                platform_button("github_user", "user"),
            ),
            self.nav_row(),
        ]

    def page_target(self) -> List[Any]:
        d = self.draft
        if not d:
            return [self.header("**Pick a platform first.**", page="Add a feed"), self.nav_row()]
        if d.get("channel_id"):
            status = f"**Ready to save.** New items from {d['title']} will be posted in <#{d['channel_id']}>."
        else:
            status = f"**Pick a channel** for {d['title']}. Updates are posted there once you save."
        rows = [
            ("Source", f"{PLATFORMS.get(d['feed_type'], 'Feed')} {source_label(d)}", None),
            ("Channel", f"<#{d['channel_id']}>" if d.get("channel_id") else "Not picked yet", None),
            ("Ping role", f"<@&{d['role_id']}>" if d.get("role_id") else "None", None),
        ]
        if d.get("filter"):
            rows.append(("Only posts matching", d["filter"], None))
        if d.get("message"):
            rows.append(("Custom message", d["message"][:200], None))
        channel_select = discord.ui.ChannelSelect(
            placeholder="Channel to post in", channel_types=FEED_CHANNEL_TYPES, min_values=1, max_values=1,
            default_values=[discord.Object(id=d["channel_id"])] if d.get("channel_id") else [],
        )
        channel_select.callback = self._on_draft_channel
        role_select = discord.ui.RoleSelect(
            placeholder="Role to ping (optional)", min_values=0, max_values=1,
            default_values=[discord.Object(id=d["role_id"])] if d.get("role_id") else [],
        )
        role_select.callback = self._on_draft_role
        return [
            self.header(status, page="Add a feed"),
            *settings_grid(rows),
            discord.ui.Separator(visible=True),
            nav_row(channel_select),
            nav_row(role_select),
            nav_row(icon_button("Save feed", "check", discord.ButtonStyle.primary, self._on_save_draft,
                                disabled=not d.get("channel_id"))),
            self.nav_row(),
        ]

    # --- manage / one feed ---
    def page_manage(self) -> List[Any]:
        items: List[Any] = [
            self.header(f"**{len(self.feeds)} of {self.limit} feeds.** Pick one to change or test it."
                        if self.feeds else "**No feeds yet.** Press Add feed on Home.", page="Manage feeds"),
            self._list_block(),
            discord.ui.Separator(visible=True),
        ]
        if self.feeds:
            options = []
            for f in self.feeds[:25]:
                ch = self.guild.get_channel(int(f["channel_id"]))
                desc = f"Error: {f['last_error']}" if f.get("last_error") else \
                    f"#{ch.name if ch else 'deleted channel'} · {feed_state(f)}"
                options.append(discord.SelectOption(
                    label=f"{PLATFORMS.get(f.get('feed_type'), 'Feed')}: {source_label(f, link=False)}"[:100],
                    value=str(f["id"]), description=desc[:100]))
            select = discord.ui.Select(placeholder="Open a feed", options=options)
            select.callback = self._on_open_feed
            items.append(nav_row(select))
        items.append(self.nav_row())
        return items

    def page_feed(self) -> List[Any]:
        f = self.feed
        if f is None:
            return [self.header("**This feed no longer exists.**", page="Feed"), self.nav_row()]
        ch = f"<#{f['channel_id']}>"
        if f.get("last_error"):
            status = f"**This feed has an error:** {str(f['last_error'])[:200]}. Change the channel or resume it to try again."
        elif f.get("enabled"):
            status = f"**This feed is on.** New items are posted in {ch}."
        else:
            status = "**This feed is paused.** Resume it to start posting again."
        webhook_on = bool(f.get("use_webhook"))
        rows = [
            ("Source", f"{PLATFORMS.get(f.get('feed_type'), 'Feed')} {source_label(f)}", None),
            ("Channel", ch, None),
            ("Ping role", f"<@&{f['ping_role_id']}>" if f.get("ping_role_id") else "None", None),
        ]
        if f.get("feed_type") in FILTER_TYPES:
            rows.append(("Only posts matching", f.get("flair_filter") or "Everything", None))
        rows += [
            ("Custom message", (f.get("custom_message") or "Default")[:200],
             icon_button("Edit", "edit", callback=self._on_edit_feed)),
            ("Post as the source (Max)", "On" if webhook_on else "Off",
             icon_button("Turn off" if webhook_on else "Turn on", "power", callback=self._on_toggle_webhook)),
            ("Posts delivered", f"{int(f.get('total_posts_delivered') or 0):,}", None),
        ]
        channel_select = discord.ui.ChannelSelect(placeholder="Move to another channel", channel_types=FEED_CHANNEL_TYPES,
                                                  min_values=1, max_values=1)
        channel_select.callback = self._on_feed_channel
        on = bool(f.get("enabled"))
        return [
            self.header(status, page=source_label(f, link=False)[:80]),
            *settings_grid(rows),
            discord.ui.Separator(visible=True),
            nav_row(channel_select),
            nav_row(
                icon_button("Test post", "test", discord.ButtonStyle.primary, self._on_test_post),
                icon_button("Pause" if on else "Resume", "pause" if on else "play", callback=self._on_toggle_feed),
                icon_button("Delete", "trash", discord.ButtonStyle.danger, self._on_delete_feed),
            ),
            self.nav_row(),
        ]

    # --- more ---
    def page_more(self) -> List[Any]:
        return [
            self.header("Remove every feed.", page="More"),
            discord.ui.TextDisplay("**Delete all feeds** removes every feed in this server. Feeds stay on or off as they are."),
            discord.ui.Separator(visible=True),
            nav_row(
                icon_button("Delete all feeds", "trash", discord.ButtonStyle.danger, self._on_delete_all,
                            disabled=not self.feeds),
            ),
            self.nav_row(),
        ]

    # --- add callbacks ---
    async def _on_draft_channel(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        self.draft["channel_id"] = int(values[0]) if values else None
        self.render()
        await self._edit(interaction)

    async def _on_draft_role(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        role = self.guild.get_role(int(values[0])) if values else None
        channel = self.guild.get_channel(self.draft.get("channel_id") or 0)
        if role is not None and not can_mention_role(interaction.user, role, channel):
            await send_result(interaction, f"You can't ping {role.mention} yourself, so a feed can't ping it either.", ok=False)
            return
        self.draft["role_id"] = role.id if role is not None else None
        self.render()
        await self._edit(interaction)

    async def _on_save_draft(self, interaction: discord.Interaction) -> None:
        d = self.draft
        if self._busy:
            await interaction.response.defer()
            return
        self._busy = True
        try:
            await interaction.response.defer()
            ok, msg, feed_id = await add_feed_subscription(
                self.bot, self.db, self.guild, interaction.user,
                channel=self.guild.get_channel(d.get("channel_id") or 0),
                feed_type=d["feed_type"], source_id=d["source_id"],
                ping_role=self.guild.get_role(d["role_id"]) if d.get("role_id") else None,
                custom_message=d.get("message"), flair_filter=d.get("filter"),
            )
            if not ok:
                await send_result(interaction, msg, ok=False)
                return
            title = d["title"]
            self.draft = {}
            self.feed_id, self.page, self._stack = feed_id, "feed", ["home", "manage"]
            text = f"Feed added: new items from {title} are posted in <#{d['channel_id']}>."
            if not self.cfg.get("enabled"):
                text += " Feeds are off, so turn them on from Home to start posting."
            await self.done(interaction, text)
        finally:
            self._busy = False

    # --- feed callbacks ---
    async def _on_open_feed(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            await interaction.response.defer()
            return
        self.feed_id = int(values[0])
        await self.go(interaction, "feed")

    async def update_feed(self, interaction: discord.Interaction, text: str, clear_error: bool = False,
                          **fields: Any) -> None:
        f = self.feed
        if f is None:
            await send_result(interaction, "This feed no longer exists.", ok=False)
            return
        await self.db.update_feed_subscription(int(f["id"]), **fields)
        if clear_error:
            await self.db.clear_feed_error(int(f["id"]))
        self.invalidate()
        await self.done(interaction, text)

    async def _on_edit_feed(self, interaction: discord.Interaction) -> None:
        if self.feed is None:
            await send_result(interaction, "This feed no longer exists.", ok=False)
            return
        await interaction.response.send_modal(FeedEditModal(self, self.feed))

    async def _on_toggle_webhook(self, interaction: discord.Interaction) -> None:
        f = self.feed
        on = not (f or {}).get("use_webhook")
        await self.update_feed(interaction, "Posts now use the source's name and avatar." if on else
                               "Posts now come from Dexel.", use_webhook=on)

    async def _on_toggle_feed(self, interaction: discord.Interaction) -> None:
        on = not (self.feed or {}).get("enabled")
        await self.update_feed(interaction, "Feed resumed." if on else "Feed paused.", clear_error=on, enabled=on)

    async def _on_feed_channel(self, interaction: discord.Interaction) -> None:
        from utils.feeds_service import check_feed_target

        values = (interaction.data or {}).get("values") or []
        channel = self.guild.get_channel(int(values[0])) if values else None
        f = self.feed
        role = self.guild.get_role(int(f["ping_role_id"])) if f and f.get("ping_role_id") else None
        problem = check_feed_target(self.guild, interaction.user, channel, role)
        if problem:
            await send_result(interaction, problem, ok=False)
            return
        await self.update_feed(interaction, f"Feed moved to {channel.mention}.", clear_error=True, channel_id=channel.id)

    async def _on_test_post(self, interaction: discord.Interaction) -> None:
        f = self.feed
        channel = self.guild.get_channel(int(f["channel_id"])) if f else None
        if channel is None:
            await send_result(interaction, "The feed's channel no longer exists. Move it to another channel.", ok=False)
            return
        await interaction.response.defer()
        ok, msg = await send_test_post(f, channel)
        await send_result(interaction, msg, ok=ok)

    async def _on_delete_feed(self, interaction: discord.Interaction) -> None:
        f = self.feed
        if not await confirm_in_place(interaction, "This feed stops posting and its settings are removed. "
                                      "This can't be undone.", confirm_label="Delete", title="Delete this feed?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        ok = bool(f) and await remove_feed_subscription(self.bot, self.db, self.guild.id, int(f["id"]))
        self.feed_id, self.page, self._stack = None, "manage", ["home"]
        await self.done(interaction, "Feed deleted." if ok else "This feed was already gone.", ok)

    async def _on_delete_all(self, interaction: discord.Interaction) -> None:
        if not await confirm_in_place(interaction, f"This deletes all {len(self.feeds)} feeds in this server. "
                                      "This can't be undone.", confirm_label="Delete all", title="Delete every feed?"):
            self.render()
            await interaction.edit_original_response(view=self)
            return
        count = 0
        for f in list(self.feeds):
            count += int(bool(await remove_feed_subscription(self.bot, self.db, self.guild.id, int(f["id"]))))
        self.page, self._stack = "home", []
        await self.done(interaction, f"Deleted {count} feed{'s' if count != 1 else ''}.")


async def setup(bot: commands.Bot) -> None:
    """Empty setup hook to prevent cog loader errors if imported as extension."""
    pass
